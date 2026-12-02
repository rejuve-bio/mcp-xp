"""Galaxy side of runs started from chat threads.

Starting a run returns at once. Reading a run that hasn't ended asks Galaxy for its state;
a run that has ended is answered from Mongo, since it never changes again.
"""

import asyncio
import base64
import binascii
import json
import logging
import re
import time
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

from bioblend import ConnectionError as GalaxyConnectionError

from app.galaxy import GalaxyClient
from app.galaxy_runs import links, status as st
from app.galaxy_runs.store import RunStore
from app.galaxy_runs.tool_model import (FILE_TYPES, describe_inputs, input_types, needs_one_of, rule_message,
                                        rules_failed, shape_inputs, type_of)

log = logging.getLogger("GalaxyRuns")

CACHE_SECONDS = 5
# A tool version's tests never change; its rules are kept a week, read with this timeout.
RULES_CACHE_SECONDS = 7 * 24 * 3600
TEST_DATA_SECONDS = 10
# An import still unfinished after this long was abandoned (e.g. mcp-xp restarted mid-call); a retry takes it over.
IMPORT_STALE_SECONDS = 120
STDERR_LINES = 20
SEARCH_LIMIT = 15
REMOVED = "Removed in Galaxy"
NOT_YOURS = "No such file for this user"
UNKNOWN = "Unknown input"
FILE_SRCS = {"hda", "hdca"}
REF_KEYS = {"src", "id", "name", "hid"}  # what a card's file reference may carry
EMPTY_FILE = (None, "", "None", [], {})
# Dataset states: usable now ("deferred" is fetched when a job needs it), failed, or still on the way.
FILE_READY = {"ok", "deferred"}
FILE_FAILED = {"error", "failed_metadata", "discarded"}
# Extensions Galaxy shows while it is still detecting an uploaded file's format.
FORMAT_PLACEHOLDERS = {"data", "auto"}
# Labels Galaxy fills in for an unlabelled workflow input; runs can't name the input by them.
GENERIC_INPUT_LABELS = {"Input Dataset", "Input Dataset Collection", "Input Parameter"}
FILE_STEPS = {"data_input", "data_collection_input"}
WORKFLOW_INPUT_STEPS = FILE_STEPS | {"parameter_input"}
# The thread ids the file service accepts on a listed item; one it can't accept would make it reject the page.
FILE_SERVICE_THREAD_ID = re.compile(r"[A-Za-z0-9_-]{1,256}")
# Thread histories read from Galaxy at the same time when listing a user's files.
HISTORY_READS_AT_ONCE = 8
PUBLIC_RUN_FIELDS = ("id", "thread_id", "proposal_id", "client_request_id", "target", "status", "galaxy_state",
                     "progress", "history_id", "outputs", "error", "created_at", "updated_at")


class GalaxyRunsError(Exception):
    """An error with the HTTP status the route should answer with."""

    def __init__(self, status_code: int, detail: Any):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


class _NotInGalaxy(Exception):
    pass


_Group = Tuple[str, Dict[str, Any], Callable[[str], Optional[str]]]  # path prefix, values, path -> input type


# "Set at least one of" rules per tool version, kept in-process as well as in Redis.
# Insertion-ordered: when full, the oldest entry is forgotten.
_RULES: Dict[str, List[Dict[str, Any]]] = {}
RULES_KEPT = 1024


def _remember_rules(key: str, rules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    while key not in _RULES and _RULES and len(_RULES) >= RULES_KEPT:
        del _RULES[next(iter(_RULES))]
    _RULES[key] = rules
    return rules


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_cursor(created_at: str, item_id: str) -> str:
    raw = json.dumps([created_at, item_id]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _read_cursor(cursor: str) -> Tuple[str, str]:
    try:
        created_at, item_id = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not all(isinstance(v, str) for v in (created_at, item_id)):
            raise ValueError
    except (ValueError, TypeError, binascii.Error):
        raise GalaxyRunsError(400, "Unknown cursor")
    return created_at, item_id


def _first_seen_order(before: List[Dict[str, Any]], now: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """`now`, with the outputs already in `before` kept in their order and new ones after them.

    Galaxy lists a tool run's outputs in job order once each job is ok, so a job finishing late would
    otherwise move its output ahead of ones already listed (and paged past).
    """
    now_by_id = {o["id"]: o for o in now}
    kept = [now_by_id[o["id"]] for o in before if o.get("id") in now_by_id]
    kept_ids = {o["id"] for o in kept}
    return kept + [o for o in now if o["id"] not in kept_ids]


def public_run(run: Dict[str, Any]) -> Dict[str, Any]:
    return {k: run.get(k) for k in PUBLIC_RUN_FIELDS}


class GalaxyRuns:

    def __init__(self, galaxy_client: GalaxyClient, username: str, store: RunStore, cache: Any = None):
        self.client = galaxy_client
        self.gi = galaxy_client.gi_client
        self.galaxy_url = galaxy_client.galaxy_url.rstrip("/")
        self.username = username
        self.store = store
        self.cache = cache  # redis.asyncio client, or None
        # history id -> its owner's username, asked once per request however many files are in it
        self._history_owners: Dict[str, "asyncio.Future[Optional[str]]"] = {}

    # ------------------------------------------------------------------ Galaxy calls

    async def _call(self, fn: Callable, *args, **kwargs):
        """Run a blocking bioblend call. Galaxy's 404 becomes _NotInGalaxy, 400/422 a 422, the rest a 502."""
        try:
            return await asyncio.to_thread(fn, *args, **kwargs)
        except GalaxyConnectionError as e:
            code = getattr(e, "status_code", None)
            message = _galaxy_message(e)
            if code == 404:
                raise _NotInGalaxy(message) from e
            if code in (400, 422):
                raise GalaxyRunsError(422, message) from e
            # 401 and 403 mean only "missing or expired token" to the platform, which refreshes and
            # then signs the user out. Galaxy rejecting the key the token carries is that case; Galaxy
            # refusing one thing (another user's dataset or history) is "not found for this user".
            if code == 401:
                raise GalaxyRunsError(401, "Galaxy did not accept the user's key") from e
            if code == 403:
                raise GalaxyRunsError(404, "Not found for this user") from e
            log.error("Galaxy call failed (%s): %s", code, message)
            raise GalaxyRunsError(502, "Galaxy failed. Safe to retry.") from e

    def _url(self, path: str) -> str:
        return f"{self.gi.url}/{path.lstrip('/')}"

    # ------------------------------------------------------------------ thread history

    async def thread_history(self, thread_id: str, create: bool = True) -> Optional[str]:
        """The thread's Galaxy history, created and tagged with the thread on first use."""
        history_id = await self.store.get_thread_history(self.username, thread_id)
        if history_id or not create:
            return history_id
        history = await self._call(self.gi.histories.create_history, name=f"Chat thread {thread_id}")
        await self._call(self.gi.histories.create_history_tag, history["id"], f"thread:{thread_id}")
        winner = await self.store.claim_thread_history(self.username, thread_id, history["id"])
        if winner != history["id"]:
            # Another request created one at the same time; keep theirs.
            try:
                await self._call(self.gi.histories.delete_history, history["id"], purge=True)
            except Exception as e:
                log.warning("Could not remove duplicate thread history %s: %s", history["id"], e)
        return winner

    # ------------------------------------------------------------------ describe / validate

    async def _tool_model(self, target: Dict[str, Any], history_id: Optional[str],
                          inputs: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        try:
            return await self._call(self.gi.tools.build, target["id"], inputs=inputs,
                                    tool_version=target.get("version") or None, history_id=history_id)
        except _NotInGalaxy:
            raise GalaxyRunsError(400, f"Unknown tool: {target['id']}")

    async def _rules(self, model: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The tool's "set at least one of" rules, learnt from its tests once per tool version.

        Tests that can't be read give no rules (logged); that never fails the caller.
        """
        tool_id, version = model.get("id"), model.get("version")
        if not tool_id:
            return []
        key = f"galaxy_runs:rules:v2:{tool_id}:{version}"
        if key in _RULES:
            return _RULES[key]
        if self.cache:
            try:
                raw = await self.cache.get(key)
                if raw:
                    return _remember_rules(key, json.loads(raw))
            except Exception as e:
                log.warning("Could not read cached rules for %s %s: %s", tool_id, version, e)
        try:
            response = await self._call(self.gi.make_get_request, self._url(f"tools/{tool_id}/test_data"),
                                        params={"tool_version": version}, timeout=TEST_DATA_SECONDS)
            if response.status_code != 200:
                raise ValueError(f"Galaxy answered {response.status_code}")
            tests = response.json()
            if not isinstance(tests, list):
                raise ValueError("Galaxy's test data is not a list")
        except Exception as e:
            log.warning("Could not read the tests of %s %s; no rules for it: %s", tool_id, version, e)
            return []
        rules = needs_one_of(model, tests)
        if self.cache:
            try:
                await self.cache.set(key, json.dumps(rules), ex=RULES_CACHE_SECONDS)
            except Exception as e:
                log.warning("Could not cache rules for %s %s: %s", tool_id, version, e)
        return _remember_rules(key, rules)

    async def _workflow(self, target: Dict[str, Any]) -> Dict[str, Any]:
        version = _int_or_none(target.get("version"))
        try:
            return await self._call(self.gi.workflows.show_workflow, target["id"], version=version)
        except _NotInGalaxy:
            raise GalaxyRunsError(400, f"Unknown workflow: {target['id']}")

    async def describe(self, thread_id: str, target: Dict[str, Any], full: bool = False) -> Dict[str, Any]:
        history_id = await self.thread_history(thread_id)
        if target["type"] == "tool":
            model = await self._tool_model(target, history_id)
            rules = await self._rules(model)
            described = describe_inputs(model, full=full, keep=(p for r in rules for p in r["needs_one_of"]))
            return {"target": {"type": "tool", "id": model.get("id", target["id"]),
                               "version": model.get("version"), "name": model.get("name")},
                    **described, "rules": rules}
        workflow = await self._workflow(target)
        files = await self.thread_files(thread_id, galaxy_formats=True)
        entries = _workflow_inputs(workflow, files["items"])
        return {"target": {"type": "workflow", "id": workflow["id"], "version": str(workflow.get("version", "")),
                           "name": workflow.get("name")},
                "inputs": entries, "all_count": len(entries)}

    async def validate(self, thread_id: str, target: Dict[str, Any], inputs: Dict[str, Any],
                       parameters: Dict[str, Any]) -> Dict[str, Any]:
        history_id = await self.thread_history(thread_id)
        if target["type"] == "tool":
            model = await self._tool_model(target, history_id)
            # Files first: a file the caller may not use is never sent to Galaxy's build, whose
            # message about it would describe another user's dataset.
            errors, _ = await self._file_problems(target, inputs, {}, history_id, model=model, ready=True)
            usable = {p: v for p, v in inputs.items() if p not in errors}
            failed = rules_failed(model, await self._rules(model), inputs)
            model = await self._tool_model(target, history_id, inputs=shape_inputs(usable, input_types(model)))
            enforced = {r["id"]: rule_message(r) for r in failed if r["enforced"]}
            for path, message in {**_flatten_errors(model.get("errors") or {}),
                                  **_missing_required_files(model, inputs), **enforced}.items():
                errors.setdefault(path, message)
            return {"valid": not errors, "errors": errors,
                    "warnings": {r["id"]: rule_message(r) for r in failed if not r["enforced"]},
                    "rules_failed": failed}
        errors, workflow = await self._file_problems(target, inputs, parameters, history_id, ready=True)
        for path, message in _label_clashes(workflow).items():
            errors.setdefault(path, message)
        known = {e["path"]: e for e in _workflow_inputs(workflow, [])}
        for label in inputs:
            if label not in known:
                errors.setdefault(label, UNKNOWN)
        for label, e in known.items():
            if not e["optional"] and inputs.get(label) in EMPTY_FILE:
                errors.setdefault(label, "Required")
        return {"valid": not errors, "errors": errors}

    @staticmethod
    def _not_ready(ref: Dict[str, Any], item: Dict[str, Any]) -> Optional[str]:
        """A file that is still uploading, or whose upload failed, can't run yet (uploads are Galaxy jobs)."""
        if ref["src"] == "hda":
            states = [item.get("state")]
        else:
            if item.get("populated_state") not in (None, "ok"):
                return "Still uploading"
            states = [(e.get("object") or {}).get("state") for e in item.get("elements") or []]
        if any(s in FILE_FAILED for s in states):
            return "Upload failed"
        if any(s not in FILE_READY for s in states):
            return "Still uploading"
        return None

    # ------------------------------------------------------------------ whose files

    async def own_file(self, ref: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The dataset (src hda) or collection (hdca) a reference names, or None unless it is in one of the
        caller's own histories.

        Galaxy shows any dataset to anyone who has its id unless the owner made it private, so Galaxy
        answering is not enough: the history it is in must belong to the caller.
        """
        if ref.get("src") not in FILE_SRCS or not isinstance(ref.get("id"), str) or not ref["id"]:
            return None
        try:
            if ref["src"] == "hda":
                item = await self._call(self.gi.datasets.show_dataset, ref["id"])
            else:
                item = await self._call(self.gi.dataset_collections.show_dataset_collection, ref["id"])
        except (_NotInGalaxy, GalaxyRunsError) as e:
            if isinstance(e, GalaxyRunsError) and e.status_code not in (404, 422):  # 422: an id Galaxy can't decode
                raise
            return None
        return item if await self.owns_history(item.get("history_id")) else None

    async def owns_history(self, history_id: Optional[str]) -> bool:
        if not history_id:
            return False
        if history_id not in self._history_owners:
            self._history_owners[history_id] = asyncio.ensure_future(self._history_owner(history_id))
        return await self._history_owners[history_id] == self.username

    async def _history_owner(self, history_id: str) -> Optional[str]:
        try:
            return (await self._call(self.gi.histories.show_history, history_id)).get("username")
        except (_NotInGalaxy, GalaxyRunsError) as e:
            if isinstance(e, GalaxyRunsError) and e.status_code not in (404, 422):
                raise
            return None

    async def _refuse_others_files(self, target: Dict[str, Any], inputs: Dict[str, Any], parameters: Dict[str, Any],
                                   history_id: Optional[str]) -> Any:
        """422, per path, for any file the caller may not use, before Galaxy is asked to use it.
        Returns the tool model or workflow it read."""
        errors, model = await self._file_problems(target, inputs, parameters, history_id)
        if errors:
            raise GalaxyRunsError(422, errors)
        return model

    async def _file_problems(self, target: Dict[str, Any], inputs: Dict[str, Any], parameters: Dict[str, Any],
                             history_id: Optional[str], model: Optional[Dict[str, Any]] = None,
                             ready: bool = False) -> Tuple[Dict[str, str], Dict[str, Any]]:
        """{path: problem} for every value that names a file the caller may not use, with the tool model
        or workflow read to find out. With ready, files still uploading or failed are problems too.

        Galaxy reads a file input many ways (bare and database ids, other srcs, "dce:N", ...); only
        {src: hda|hdca, id} can be checked, so any other value for a file input is refused. Workflow
        step parameters are checked the same way, against each step's own inputs.
        """
        errors: Dict[str, str] = {}
        if target["type"] == "tool":
            model = model or await self._tool_model(target, history_id)
            types = input_types(model)
            groups = [("", inputs, lambda p: (type_of(types, p) or {}).get("type"))]
        else:
            model = await self._workflow(target)
            groups = await self._workflow_groups(model, inputs, parameters or {}, history_id, errors)
        refs: List[Tuple[str, Dict[str, Any]]] = []
        for prefix, values, kind_of in groups:
            for path, value in values.items():
                kind = kind_of(path)
                if kind is None:
                    errors[prefix + path] = UNKNOWN
                elif kind in FILE_TYPES and not _file_shaped(value):
                    errors[prefix + path] = NOT_YOURS
                else:
                    refs.extend((prefix + path, ref) for ref in _file_refs(value))
        errors.update(await self._ref_problems(refs, ready))
        return errors, model

    async def _workflow_groups(self, workflow: Dict[str, Any], inputs: Dict[str, Any], parameters: Dict[str, Any],
                               history_id: Optional[str], errors: Dict[str, str]) -> List[_Group]:
        """(path prefix, values, path -> input type) for a workflow's inputs and each step's parameters,
        found the way Galaxy finds them (run_request._normalize_inputs and _step_parameters)."""
        steps = list((workflow.get("steps") or {}).values())
        # Input paths as describe names them; any other key is not an input of this workflow.
        paths = {path: ("data" if step.get("type") in FILE_STEPS else "any")
                 for _, step, path, _ in _input_steps(workflow)}
        groups: List[_Group] = [("", inputs, paths.get)]
        step_keys = [[str(k) for k in (s.get("tool_id"), s.get("id"), s.get("uuid")) if k is not None] for s in steps]
        for key, value in parameters.items():
            if not isinstance(value, dict) or not any(str(key) in keys for keys in step_keys):
                errors[f"parameters|{key}"] = "Unknown step"
        tools: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = {}
        for step, keys in zip(steps, step_keys):
            merged: Dict[str, Any] = {}
            for k in keys:
                if isinstance(parameters.get(k), dict):
                    merged.update(parameters[k])
            if not merged:
                continue
            if "param" in merged and "value" in merged:
                merged[merged.pop("param")] = merged.pop("value")
            kind = step.get("type")
            if kind == "tool":
                tool = (step.get("tool_id"), step.get("tool_version") or "")
                if tool not in tools:
                    tools[tool] = input_types(await self._tool_model({"id": tool[0], "version": tool[1]}, history_id))
                kind_of = (lambda types: lambda p: (type_of(types, p) or {}).get("type"))(tools[tool])
            elif kind in FILE_STEPS:
                kind_of = lambda p: "data"  # noqa: E731
            elif kind == "parameter_input":
                kind_of = lambda p: "any"  # noqa: E731
            else:
                kind_of = lambda p: None  # noqa: E731
            groups.append((f"parameters|{step.get('id')}|", _flatten_step_params(merged), kind_of))
        return groups

    async def _ref_problems(self, refs: List[Tuple[str, Dict[str, Any]]], ready: bool) -> Dict[str, str]:
        """Each file is asked for once, all at the same time."""
        unique = {_ref_key(ref): ref for _, ref in refs}
        found = dict(zip(unique, await asyncio.gather(*(self.own_file(ref) for ref in unique.values()))))
        errors: Dict[str, str] = {}
        for path, ref in refs:
            if path in errors:
                continue
            item = found[_ref_key(ref)]
            problem = NOT_YOURS if item is None else (self._not_ready(ref, item) if ready else None)
            if problem:
                errors[path] = problem
        return errors

    # ------------------------------------------------------------------ search / files

    async def search(self, q: str, kind: Optional[str]) -> Dict[str, Any]:
        items: List[Dict[str, Any]] = []
        if kind in (None, "tool"):
            response = await self._call(self.gi.make_get_request, self._url("tools"), params={"q": q})
            ids = response.json() if response.status_code == 200 else []
            ids = list(dict.fromkeys(i for i in ids if isinstance(i, str)))[:SEARCH_LIMIT]
            tools = await asyncio.gather(*(self._show_tool(i) for i in ids))
            items.extend(t for t in tools if t)
        if kind in (None, "workflow"):
            needle = q.lower()
            for w in await self._call(self.gi.workflows.get_workflows):
                if needle in (w.get("name") or "").lower() or any(needle in t.lower() for t in w.get("tags") or []):
                    items.append({"type": "workflow", "id": w["id"], "version": None,
                                  "name": w.get("name"), "description": w.get("annotation")})
        return {"items": items, "next_cursor": None}

    async def _show_tool(self, tool_id: str) -> Optional[Dict[str, Any]]:
        try:
            t = await self._call(self.gi.tools.show_tool, tool_id)
        except (_NotInGalaxy, GalaxyRunsError):
            return None
        return {"type": "tool", "id": t.get("id", tool_id), "version": t.get("version"),
                "name": t.get("name"), "description": t.get("description")}

    async def thread_files(self, thread_id: str, galaxy_formats: bool = False) -> Dict[str, Any]:
        """galaxy_formats keeps Galaxy's extension as is, instead of "auto" while Galaxy is still detecting it."""
        history_id = await self.thread_history(thread_id, create=False)
        if not history_id:
            return {"items": [], "next_cursor": None}
        contents = await self._history_contents(history_id)
        items = [_content_item(c, galaxy_formats) for c in sorted(contents, key=lambda c: c.get("hid") or 0)]
        return {"items": items, "next_cursor": None}

    async def _history_contents(self, history_id: str) -> List[Dict[str, Any]]:
        return await self._call(self.gi.histories.show_history, history_id, contents=True, deleted=False, visible=True)

    # ------------------------------------------------------------------ import by link

    async def import_dataset(self, thread_id: str, url: str, name: str, deferred: bool, client_request_id: str,
                             sha256: Optional[str], fmt: Optional[str]) -> Tuple[Dict[str, Any], bool]:
        """A dataset in the thread's history made from a link (the file service's deliveries).

        Deferred, Galaxy keeps only the link and fetches the bytes when a job needs them. Returns
        (dataset, repeat): a repeated client_request_id returns the dataset made the first time.
        """
        if not await self._claim_import(client_request_id):
            return await self._repeat_import(client_request_id), True
        try:
            history_id = await self._import_history(thread_id)
            element: Dict[str, Any] = {"src": "url", "url": url, "name": name, "ext": fmt or "auto",
                                       "deferred": deferred}
            if sha256:
                element["hashes"] = [{"hash_function": "SHA-256", "hash_value": sha256}]
            payload = {"history_id": history_id,
                       "targets": [{"destination": {"type": "hdas"}, "elements": [element]}]}
            response = await self._fetch_link(payload, url)
            out = ((response or {}).get("outputs") or [{}])[0]
            if not out.get("id"):
                raise GalaxyRunsError(502, "Galaxy accepted the link but made no dataset. Safe to retry.")
            ext = out.get("extension") or out.get("file_ext")
            dataset = {"id": out["id"], "name": out.get("name") or name, "state": out.get("state"),
                       "format": ext if ext and ext != "auto" else "auto", "history_id": history_id}
            await self.store.save_import(self.username, client_request_id, dataset)
        except BaseException:
            # Nothing usable was recorded: let a retry make it (a dataset Galaxy did make stays unused).
            await self.store.release_import(self.username, client_request_id)
            raise
        return dataset, False

    async def _claim_import(self, client_request_id: str) -> bool:
        now = time.time()
        if await self.store.claim_import(self.username, client_request_id, now):
            return True
        record = await self.store.get_import(self.username, client_request_id)
        if record and not record.get("dataset") and now - (record.get("claimed_at") or 0) > IMPORT_STALE_SECONDS:
            await self.store.release_import(self.username, client_request_id)
            return await self.store.claim_import(self.username, client_request_id, now)
        return False

    async def _import_history(self, thread_id: str) -> str:
        """The thread's history; Galaxy refusing it is a refusal here, never 404 (read as "not deployed")."""
        try:
            return await self.thread_history(thread_id)
        except _NotInGalaxy as e:
            raise GalaxyRunsError(422, f"Galaxy refused the thread's history: {e}") from None
        except GalaxyRunsError as e:
            if e.status_code == 404:
                raise GalaxyRunsError(422, "Galaxy refused the thread's history.") from None
            raise

    async def _fetch_link(self, payload: Dict[str, Any], url: str) -> Dict[str, Any]:
        """Galaxy's fetch API with the link. Its messages may quote the link, which carries a token, so
        they are redacted before they are logged or answered. Galaxy's 404/403 are refusals here, never
        404: the file service reads a 404 from this route as "not deployed"."""
        try:
            return await asyncio.to_thread(self.gi.make_post_request, self._url("tools/fetch"), payload=payload)
        except GalaxyConnectionError as e:
            code = getattr(e, "status_code", None)
            message = _redact_link(_galaxy_message(e), url)
            if code == 401:
                raise GalaxyRunsError(401, "Galaxy did not accept the user's key") from None
            if code in (400, 403, 404, 422):
                raise GalaxyRunsError(422, message if isinstance(message, str) else "Galaxy refused the file.") from None
            log.error("Galaxy import failed (%s): %s", code, message)
            raise GalaxyRunsError(502, "Galaxy failed. Safe to retry.") from None

    async def _repeat_import(self, client_request_id: str) -> Dict[str, Any]:
        # The first request may still be talking to Galaxy; give it a few seconds.
        for _ in range(20):
            record = await self.store.get_import(self.username, client_request_id)
            if record is None:
                break  # the first request failed and let go: this one may try again
            if record.get("dataset"):
                return record["dataset"]
            await asyncio.sleep(0.5)
        raise GalaxyRunsError(502, "The first request for this file is still running. Safe to retry.")

    # ------------------------------------------------------------------ start a run

    async def start_run(self, thread_id: str, proposal_id: str, client_request_id: str, target: Dict[str, Any],
                        inputs: Dict[str, Any], parameters: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        """Returns (run, repeat). A repeated client_request_id returns the stored run and starts nothing."""
        run_id = f"run_{uuid.uuid4().hex[:16]}"
        if not await self.store.claim_request(self.username, client_request_id, run_id):
            return await self._repeat(client_request_id), True
        try:
            history_id = await self.thread_history(thread_id)
            model = await self._refuse_others_files(target, inputs, parameters, history_id)
            if target["type"] == "tool":
                failed = rules_failed(model, await self._rules(model), inputs)
                enforced = {r["id"]: rule_message(r) for r in failed if r["enforced"]}
                if enforced:
                    raise GalaxyRunsError(422, enforced)
                for r in failed:
                    log.info("Starting %s with a rule its tests suggest left empty (%s)", target["id"], r["label"])
                started = await self._start_tool(target, history_id, inputs, model)
            else:
                started = await self._start_workflow(target, history_id, inputs, parameters, model)
        except Exception:
            await self.store.release_request(self.username, client_request_id)
            raise
        now = _now()
        run = {
            "id": run_id, "thread_id": thread_id, "proposal_id": proposal_id,
            "client_request_id": client_request_id, "history_id": history_id,
            "status": st.QUEUED, "galaxy_state": "new", "outputs": [], "error": None,
            "created_at": now, "updated_at": now, **started,
        }
        await self.store.save_run(self.username, run)
        return public_run(run), False

    async def _repeat(self, client_request_id: str) -> Dict[str, Any]:
        run_id = await self.store.get_request(self.username, client_request_id)
        # The first request may still be starting the run; give it a few seconds.
        for _ in range(20):
            if run_id:
                run = await self.store.get_run(self.username, run_id)
                if run:
                    return await self.read_run(run_id)
            await asyncio.sleep(0.5)
            run_id = run_id or await self.store.get_request(self.username, client_request_id)
        raise GalaxyRunsError(502, "The first request for this run is still starting. Safe to retry.")

    async def _start_tool(self, target: Dict[str, Any], history_id: str, inputs: Dict[str, Any],
                          model: Dict[str, Any]) -> Dict[str, Any]:
        payload = {"tool_id": model.get("id", target["id"]), "tool_version": model.get("version"),
                   "history_id": history_id, "inputs": shape_inputs(inputs, input_types(model))}
        response = await self._call(self.gi.make_post_request, self._url("tools"), payload=payload)
        jobs = response.get("jobs") or []
        if not jobs:
            raise GalaxyRunsError(422, response.get("errors") or "Galaxy started no job for these inputs.")
        outputs_meta = {o["id"]: {"id": o["id"], "name": o.get("name"), "format": o.get("file_ext")}
                        for o in response.get("outputs") or []}
        collections = (response.get("output_collections") or []) + (response.get("implicit_collections") or [])
        return {
            "target": {"type": "tool", "id": payload["tool_id"], "version": model.get("version"), "name": model.get("name")},
            "job_ids": [j["id"] for j in jobs],
            "outputs_meta": outputs_meta,
            "collection_ids": [c["id"] for c in collections if c.get("id")],
            "progress": {"jobs_done": 0, "jobs_total": len(jobs), "steps_done": 0, "steps_total": 1},
        }

    async def _start_workflow(self, target: Dict[str, Any], history_id: str, inputs: Dict[str, Any],
                              parameters: Dict[str, Any], workflow: Dict[str, Any]) -> Dict[str, Any]:
        steps_total = sum(1 for s in (workflow.get("steps") or {}).values() if s.get("type") not in WORKFLOW_INPUT_STEPS)
        clashes = _label_clashes(workflow)
        if clashes:
            raise GalaxyRunsError(422, clashes)
        # An unlabelled input has no name Galaxy knows, so its fallback path goes by step index.
        by_index = {path: index for index, _, path, labelled in _input_steps(workflow) if not labelled}
        inputs = {by_index.get(path, path): value for path, value in inputs.items()}
        invocation = await self._call(
            self.gi.workflows.invoke_workflow, workflow["id"], inputs=inputs, params=parameters or None,
            history_id=history_id, inputs_by="step_index|name", version=_int_or_none(target.get("version")))
        return {
            "target": {"type": "workflow", "id": workflow["id"], "version": str(workflow.get("version", "")),
                       "name": workflow.get("name")},
            "invocation_id": invocation["id"],
            "steps_total": steps_total,
            "outputs_meta": {},
            "progress": {"jobs_done": 0, "jobs_total": 0, "steps_done": 0, "steps_total": steps_total},
        }

    # ------------------------------------------------------------------ read runs

    async def read_run(self, run_id: str) -> Dict[str, Any]:
        run = await self.store.get_run(self.username, run_id)
        if not run:
            raise GalaxyRunsError(404, "No such run")
        return await self._fresh(run)

    async def list_runs(self, thread_id: str) -> Dict[str, Any]:
        runs = await self.store.list_runs(self.username, thread_id)
        items = await asyncio.gather(*(self._fresh(r) for r in runs))
        return {"items": list(items), "next_cursor": None}

    async def list_files(self, cursor: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        """Every dataset and collection in the user's thread histories, newest first, as threads/{id}/files
        lists them, each with its `thread_id`, `created_at` (Galaxy's), and `run_id` when one of the user's
        runs made it (else null). Uploads and imports are listed too; hidden and deleted items aren't.

        Threads whose id the file service can't accept are left out. A history Galaxy can't be read for is
        left out of this listing (logged); Galaxy rejecting the user's key fails it (401). Runs still going
        are read from Galaxy first, so outputs they just made name their run.

        The cursor names the (created_at, id) of the last item given: items made between pages are not
        listed, and nothing repeats or is skipped.
        """
        after = _read_cursor(cursor) if cursor else None
        histories = {t: h for t, h in (await self.store.list_thread_histories(self.username)).items()
                     if FILE_SERVICE_THREAD_ID.fullmatch(t)}
        runs = await self.store.list_user_runs(self.username)
        await asyncio.gather(*(self._fresh_or_stored(r) for r in runs))  # updates each run in place
        made_by = _made_by(runs)
        at_once = asyncio.Semaphore(HISTORY_READS_AT_ONCE)

        async def read(thread_id: str, history_id: str) -> Tuple[str, List[Dict[str, Any]]]:
            async with at_once:
                return thread_id, await self._history_contents_or_none(thread_id, history_id)

        items = []
        for thread_id, contents in await asyncio.gather(*(read(t, h) for t, h in histories.items())):
            for c in contents:
                item = _content_item(c)
                item.update(thread_id=thread_id, run_id=_run_of(c, item, made_by), created_at=c.get("create_time"))
                items.append(item)
        items.sort(key=_file_key, reverse=True)
        if after:
            items = [i for i in items if _file_key(i) < after]
        page = items[:limit]
        more = len(items) > limit
        return {"items": page, "next_cursor": _make_cursor(*_file_key(page[-1])) if more else None}

    async def _history_contents_or_none(self, thread_id: str, history_id: str) -> List[Dict[str, Any]]:
        try:
            return await self._history_contents(history_id)
        except GalaxyRunsError as e:
            if e.status_code == 401:
                raise
            log.warning("Thread %s history %s not read, its files not listed: %s", thread_id, history_id, e)
        except Exception as e:
            log.warning("Thread %s history %s not read, its files not listed: %r", thread_id, history_id, e)
        return []

    async def _fresh_or_stored(self, run: Dict[str, Any]) -> Dict[str, Any]:
        """The run as fresh as Galaxy, or as last stored if Galaxy can't be read for it, so one run can't fail a
        listing. Galaxy rejecting the user's key (401) is not about one run and still fails it."""
        stored = public_run(run)
        try:
            return await self._fresh(run)
        except GalaxyRunsError as e:
            if e.status_code == 401:
                raise
            log.warning("Run %s not refreshed, listing its stored outputs: %s", run.get("id"), e)
        except Exception as e:
            log.warning("Run %s not refreshed, listing its stored outputs: %r", run.get("id"), e)
        return stored

    async def _fresh(self, run: Dict[str, Any]) -> Dict[str, Any]:
        """Ask Galaxy about a run that hasn't ended. Several readers within 5 s share one answer."""
        if st.is_final(run.get("status", "")):
            return public_run(run)
        cached = await self._cache_get(run["id"])
        if cached:
            return cached
        try:
            snapshot = await (self._read_tool(run) if run.get("job_ids") else self._read_workflow(run))
        except _NotInGalaxy:
            snapshot = {"status": st.CANCELLED, "galaxy_state": "deleted", "progress": run.get("progress"),
                        "outputs": run.get("outputs") or [], "error": {"step": None, "message": REMOVED}}
        snapshot["status"] = st.no_going_back(run.get("status"), snapshot["status"])
        snapshot["outputs"] = _first_seen_order(run.get("outputs") or [], snapshot["outputs"])
        changed = any(run.get(k) != snapshot.get(k) for k in ("status", "galaxy_state", "progress", "outputs", "error"))
        changed = changed or ("collection_ids" in snapshot and run.get("collection_ids") != snapshot["collection_ids"])
        run.update(snapshot)
        if changed:
            run["updated_at"] = _now()
            await self.store.save_run(self.username, run)
        view = public_run(run)
        await self._cache_set(run["id"], view)
        return view

    async def _read_tool(self, run: Dict[str, Any]) -> Dict[str, Any]:
        jobs = await asyncio.gather(*(self._call(self.gi.jobs.show_job, j) for j in run["job_ids"]))
        states = [j.get("state") for j in jobs]
        status, galaxy_state = st.tool_run_status(states)
        done = sum(1 for s in states if st.is_final(st.job_status(s)))
        meta = run.get("outputs_meta") or {}
        outputs = []
        for job in jobs:
            if job.get("state") != "ok":
                continue
            for name, out in (job.get("outputs") or {}).items():
                if out.get("src", "hda") == "hda":
                    outputs.append(meta.get(out["id"]) or {"id": out["id"], "name": name, "format": None})
        error = None
        if status == st.FAILED:
            failed = next(j for j in jobs if st.job_status(j.get("state")) == st.FAILED)
            error = {"step": None, "message": await self._job_error(failed["id"])}
        return {"status": status, "galaxy_state": galaxy_state, "outputs": outputs, "error": error,
                "progress": {"jobs_done": done, "jobs_total": len(jobs),
                             "steps_done": 1 if st.is_final(status) else 0, "steps_total": 1}}

    async def _read_workflow(self, run: Dict[str, Any]) -> Dict[str, Any]:
        invocation_id = run["invocation_id"]
        invocation, steps = await asyncio.gather(
            self._call(self.gi.invocations.show_invocation, invocation_id),
            self._call(self.gi.invocations.get_invocation_step_jobs_summary, invocation_id))
        counts: Dict[str, int] = {}
        steps_done = 0
        for step in steps:
            step_states = step.get("states") or {}
            for s, n in step_states.items():
                counts[s] = counts.get(s, 0) + n
            if step_states and all(st.is_final(st.job_status(s)) for s, n in step_states.items() if n):
                steps_done += 1
        status, galaxy_state = st.invocation_run_status(invocation.get("state"), counts)
        jobs_total = sum(counts.values())
        jobs_done = sum(n for s, n in counts.items() if st.is_final(st.job_status(s)))

        meta = run.setdefault("outputs_meta", {})
        outputs = []
        for out in (invocation.get("outputs") or {}).values():
            if out.get("src") != "hda":
                continue
            known = meta.get(out["id"])
            if not known:
                dataset = await self._call(self.gi.datasets.show_dataset, out["id"])
                if dataset.get("state") != "ok":
                    continue
                known = meta[out["id"]] = {"id": out["id"], "name": dataset.get("name"),
                                           "format": dataset.get("extension") or dataset.get("file_ext")}
            outputs.append(known)

        collection_ids = [c["id"] for c in (invocation.get("output_collections") or {}).values() if c.get("id")]

        error = None
        if status == st.FAILED:
            error = await self._workflow_error(invocation)
        steps_total = run.get("steps_total") or len(steps)
        return {"status": status, "galaxy_state": galaxy_state, "outputs": outputs, "error": error,
                "outputs_meta": meta, "collection_ids": collection_ids,
                "progress": {"jobs_done": jobs_done, "jobs_total": jobs_total,
                             "steps_done": min(steps_done, steps_total), "steps_total": steps_total}}

    async def _job_error(self, job_id: str) -> str:
        try:
            job = await self._call(self.gi.jobs.show_job, job_id, full_details=True)
        except (_NotInGalaxy, GalaxyRunsError):
            return "The job failed."
        text = job.get("tool_stderr") or job.get("stderr") or job.get("job_stderr") or job.get("info") or ""
        lines = [line for line in str(text).strip().splitlines() if line.strip()]
        return "\n".join(lines[-STDERR_LINES:]) or "The job failed."

    async def _workflow_error(self, invocation: Dict[str, Any]) -> Dict[str, Any]:
        jobs = await self._call(self.gi.jobs.get_jobs, invocation_id=invocation["id"], state="error", limit=1)
        if not jobs:
            messages = invocation.get("messages") or []
            reason = messages[0].get("reason") if messages and isinstance(messages[0], dict) else None
            return {"step": None, "message": reason or "The workflow failed."}
        job_id = jobs[0]["id"]
        step_name = None
        for step in invocation.get("steps") or []:
            if step.get("job_id") == job_id:
                step_name = step.get("workflow_step_label") or f"Step {int(step.get('order_index', 0)) + 1}"
                break
        return {"step": step_name, "message": await self._job_error(job_id)}

    # ------------------------------------------------------------------ cancel

    async def cancel_run(self, run_id: str) -> Dict[str, Any]:
        run = await self.store.get_run(self.username, run_id)
        if not run:
            raise GalaxyRunsError(404, "No such run")
        if st.is_final(run.get("status", "")):
            return public_run(run)
        try:
            if run.get("job_ids"):
                await asyncio.gather(*(self._call(self.gi.jobs.cancel_job, j) for j in run["job_ids"]))
            else:
                await self._call(self.gi.invocations.cancel_invocation, run["invocation_id"])
        except _NotInGalaxy:
            pass  # already gone; the read below ends it as removed
        await self._cache_clear(run_id)
        # Still running until Galaxy confirms; a later read shows cancelled.
        return await self._fresh(run)

    # ------------------------------------------------------------------ Open in Galaxy

    async def link(self, thread_id: str, proposal_id: str, target: Dict[str, Any], inputs: Dict[str, Any],
                   parameters: Dict[str, Any]) -> Dict[str, Any]:
        history_id = await self.thread_history(thread_id) if target["type"] == "tool" else None
        await self._refuse_others_files(target, inputs, parameters, history_id)
        if target["type"] == "workflow":
            payload = {"workflow_id": target["id"], "workflow_target_type": "stored_workflow",
                       "request_state": inputs, "public": False}
            landing = await self._call(self.gi.make_post_request, self._url("workflow_landings"), payload=payload)
            return {"url": links.workflow_landing_url(self.galaxy_url, landing["uuid"]),
                    "kind": "workflow_landing", "not_carried": sorted(parameters or {})}

        runs = [r for r in await self.store.list_runs(self.username, thread_id)
                if r.get("proposal_id") == proposal_id and r.get("job_ids")]
        if runs:
            return {"url": links.rerun_url(self.galaxy_url, runs[0]["job_ids"][-1]), "kind": "rerun", "not_carried": []}
        url, not_carried = links.tool_form_url(self.galaxy_url, target["id"], target.get("version") or "",
                                               history_id, inputs)
        return {"url": url, "kind": "tool_form", "not_carried": not_carried}

    # ------------------------------------------------------------------ cache

    def _cache_key(self, run_id: str) -> str:
        return f"galaxy_run:{self.username}:{run_id}"

    async def _cache_get(self, run_id: str) -> Optional[Dict[str, Any]]:
        if not self.cache:
            return None
        try:
            raw = await self.cache.get(self._cache_key(run_id))
            return json.loads(raw) if raw else None
        except Exception as e:
            log.debug("Run cache read failed: %s", e)
            return None

    async def _cache_set(self, run_id: str, view: Dict[str, Any]) -> None:
        if not self.cache:
            return
        try:
            await self.cache.set(self._cache_key(run_id), json.dumps(view), ex=CACHE_SECONDS)
        except Exception as e:
            log.debug("Run cache write failed: %s", e)

    async def _cache_clear(self, run_id: str) -> None:
        if not self.cache:
            return
        try:
            await self.cache.delete(self._cache_key(run_id))
        except Exception as e:
            log.debug("Run cache clear failed: %s", e)


# ---------------------------------------------------------------------- helpers

def _content_item(c: Dict[str, Any], galaxy_formats: bool = False) -> Dict[str, Any]:
    """A history content (dataset or collection) as the file listings give it."""
    collection = c.get("history_content_type") == "dataset_collection"
    item = {"src": "hdca" if collection else "hda", "id": c["id"], "name": c.get("name"),
            "hid": c.get("hid"), "state": c.get("state") or c.get("populated_state")}
    if collection:
        item["collection_type"] = c.get("collection_type")
    else:
        detecting = item["state"] not in FILE_READY | FILE_FAILED and c.get("extension") in FORMAT_PLACEHOLDERS
        item["format"] = "auto" if detecting and not galaxy_formats else c.get("extension")
        build = c.get("genome_build")
        item["genome_build"] = None if build in (None, "", "?") else build  # Galaxy writes "?" for unset
    return item


def _file_key(item: Dict[str, Any]) -> Tuple[str, str]:
    return item.get("created_at") or "", item["id"]


def _made_by(runs: List[Dict[str, Any]]) -> Dict[Tuple[str, str], str]:
    """(kind, id) -> run id: the datasets, collections and jobs each run is known to have made."""
    made: Dict[Tuple[str, str], str] = {}
    for run in sorted(runs, key=lambda r: r.get("created_at") or ""):  # a later run claiming an id wins
        for out in run.get("outputs") or []:
            made[("hda", out["id"])] = run["id"]
        for dataset_id in run.get("outputs_meta") or {}:
            made[("hda", dataset_id)] = run["id"]
        for collection_id in run.get("collection_ids") or []:
            made[("hdca", collection_id)] = run["id"]
        for job_id in run.get("job_ids") or []:
            made[("job", job_id)] = run["id"]
    return made


def _run_of(content: Dict[str, Any], item: Dict[str, Any], made_by: Dict[Tuple[str, str], str]) -> Optional[str]:
    run_id = made_by.get((item["src"], item["id"]))
    if not run_id and item["src"] == "hdca" and content.get("job_source_type") == "Job":
        run_id = made_by.get(("job", content.get("job_source_id")))
    return run_id


def _galaxy_message(e: GalaxyConnectionError) -> Any:
    body = getattr(e, "body", None)
    try:
        parsed = json.loads(body) if isinstance(body, (str, bytes)) else body
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed.get("err_msg") or parsed.get("detail") or parsed
    return str(body or e)


_LINK_TOKEN = re.compile(r"/v1/links/[^/\s\"'<>]+")


_LINK_TOKEN_ENCODED = re.compile(r"%2Fv1%2Flinks%2F[^%\s\"'<>]+", re.IGNORECASE)


def _redact_link(message: Any, url: str) -> Any:
    """Galaxy's message without the link or its token, also inside lists and when URL-encoded."""
    if isinstance(message, dict):
        return {k: _redact_link(v, url) for k, v in message.items()}
    if isinstance(message, list):
        return [_redact_link(v, url) for v in message]
    if not isinstance(message, str):
        return message
    for form in (url, quote(url, safe="")):
        message = message.replace(form, "<link>")
    message = _LINK_TOKEN.sub("/v1/links/<redacted>", message)
    return _LINK_TOKEN_ENCODED.sub("%2Fv1%2Flinks%2F<redacted>", message)


def _int_or_none(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _file_refs(value: Any) -> List[Dict[str, Any]]:
    """Each {src, ...} a value holds, also inside lists, batch values and nested settings.
    A src other than hda or hdca is never the caller's (own_file says None)."""
    if isinstance(value, dict):
        if "src" in value:
            return [value]
        return [ref for v in value.values() for ref in _file_refs(v)]
    if isinstance(value, list):
        return [ref for v in value for ref in _file_refs(v)]
    return []


def _ref_key(ref: Dict[str, Any]) -> Tuple[str, str]:
    return repr(ref.get("src")), repr(ref.get("id"))


def _is_ref(value: Any) -> bool:
    return (isinstance(value, dict) and set(value) <= REF_KEYS and value.get("src") in FILE_SRCS
            and isinstance(value.get("id"), str) and bool(value["id"]))


def _file_shaped(value: Any) -> bool:
    """Empty, {src: hda|hdca, id}, a list of them, or Galaxy's {"values": [...], "batch": ...} of them."""
    if any(value == e and type(value) is type(e) for e in EMPTY_FILE):
        return True
    if isinstance(value, dict) and "values" in value:
        value = value["values"] if set(value) <= {"values", "batch"} else None
        return isinstance(value, list) and bool(value) and all(_is_ref(v) for v in value)
    if isinstance(value, list):
        return all(_is_ref(v) for v in value)
    return _is_ref(value)


def _flatten_step_params(params: Dict[str, Any], prefix: str = "") -> Dict[str, Any]:
    """Nested step parameters as Galaxy flattens them ('a|b'), keeping {src, id} values whole."""
    flat: Dict[str, Any] = {}
    for key, value in params.items():
        path = f"{prefix}|{key}" if prefix else str(key)
        if isinstance(value, dict) and not ("src" in value and "id" in value) and key != "__POST_JOB_ACTIONS__":
            flat.update(_flatten_step_params(value, path))
        else:
            flat[path] = value
    return flat


def _flatten_errors(errors: Any, prefix: str = "") -> Dict[str, str]:
    """Galaxy's build errors, nested or flat, as {path: message}."""
    flat: Dict[str, str] = {}
    if isinstance(errors, dict):
        for k, v in errors.items():
            flat.update(_flatten_errors(v, f"{prefix}{k}|" if isinstance(v, dict) else f"{prefix}{k}"))
    elif isinstance(errors, list):
        for i, v in enumerate(errors):
            flat.update(_flatten_errors(v, f"{prefix}{i}|"))
    elif errors:
        flat[prefix.rstrip("|")] = str(errors)
    return flat


def _missing_required_files(model: Dict[str, Any], inputs: Dict[str, Any]) -> Dict[str, str]:
    """Required file inputs, in the branches the given inputs select, that have no value."""
    entries = describe_inputs(model, full=True)["inputs"]
    chosen = {e["path"]: inputs.get(e["path"], e.get("default")) for e in entries if e.get("selector")}
    missing = {}
    for e in entries:
        if e["type"] not in ("data", "data_collection") or e.get("optional"):
            continue
        applies = all(_matches_when(chosen.get(p), v) for p, v in (e.get("when") or {}).items())
        if applies and inputs.get(e["path"]) in (None, "", [], {}):
            missing[e["path"]] = "Required"
    return missing


def _matches_when(value: Any, expected: Any) -> bool:
    expected_values = expected if isinstance(expected, list) else [expected]
    return str(value) in {str(v) for v in expected_values}


def _input_steps(workflow: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any], str, bool]]:
    """(step index, step, path, labelled) for each workflow input step.

    Galaxy 26.1 steps carry no label: it is in the top-level inputs map, keyed by step index. A labelled input's
    path is that label, the name Galaxy invokes it by. An unlabelled input (Galaxy fills in a generic label) is
    "Input <step index>" ("Input <step index> (unlabelled)" if a real label is already that): unique and stable,
    and runs send it to Galaxy by step index.
    """
    labels = {str(k): (v or {}).get("label") for k, v in (workflow.get("inputs") or {}).items()}
    steps = [(str(index), step, labels.get(str(index)) or step.get("label"))
             for index, step in sorted((workflow.get("steps") or {}).items(), key=lambda kv: int(kv[0]))
             if step.get("type") in WORKFLOW_INPUT_STEPS]
    real = {label for _, _, label in steps if label and label not in GENERIC_INPUT_LABELS}
    found = []
    for index, step, label in steps:
        if label in real:
            found.append((index, step, label, True))
        else:
            fallback = f"Input {index}"
            found.append((index, step, fallback if fallback not in real else f"{fallback} (unlabelled)", False))
    return found


def _label_clashes(workflow: Dict[str, Any]) -> Dict[str, str]:
    """Labels that are another input step's number: with inputs_by="step_index|name" Galaxy can't tell them apart."""
    found = _input_steps(workflow)
    indexes = {index for index, _, _, _ in found}
    return {path: "Rename this input in Galaxy: its label is also a step number"
            for index, _, path, labelled in found if labelled and path != index and path in indexes}


def _workflow_inputs(workflow: Dict[str, Any], files: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """A workflow's inputs by path (see _input_steps), with the thread's matching files for file inputs."""
    entries = []
    for _, step, label, _ in _input_steps(workflow):
        kind = step.get("type")
        tool_inputs = step.get("tool_inputs") or {}
        entry: Dict[str, Any] = {"path": label, "label": label, "optional": bool(tool_inputs.get("optional", False))}
        if kind == "parameter_input":
            entry["type"] = tool_inputs.get("parameter_type", "text")
            if tool_inputs.get("default") is not None:
                entry["default"] = tool_inputs["default"]
        else:
            entry["type"] = "data" if kind == "data_input" else "data_collection"
            formats = tool_inputs.get("format") or []
            entry["formats"] = formats if isinstance(formats, list) else [formats]
            if kind == "data_collection_input" and tool_inputs.get("collection_type"):
                entry["collection_types"] = [tool_inputs["collection_type"]]
            src = "hda" if kind == "data_input" else "hdca"
            matches = [{"src": f["src"], "id": f["id"], "name": f.get("name"), "hid": f.get("hid")}
                       for f in files if f.get("src") == src
                       and (not entry["formats"] or src == "hdca" or f.get("format") in entry["formats"])]
            if matches:
                entry["matches"] = matches
        entries.append(entry)
    return entries
