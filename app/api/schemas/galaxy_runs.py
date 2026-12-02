from typing import Annotated, Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

Id = Annotated[str, Field(min_length=1, max_length=256)]

THREAD = "8d2f0c1e-4b7a-4c39-9e21-5f6a7b8c9d0e"
FASTP = "toolshed.g2.bx.psu.edu/repos/iuc/fastp/fastp/1.3.7+galaxy0"


# ---------------------------------------------------------------- requests

class Target(BaseModel):
    type: Literal["tool", "workflow"]
    id: str = Field(..., min_length=1, max_length=512, description="A tool's full ToolShed id, or a stored workflow id")
    version: Optional[str] = None

    model_config = ConfigDict(json_schema_extra={"example": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0"}})


class DescribeRequest(BaseModel):
    thread_id: Id
    target: Target

    model_config = ConfigDict(json_schema_extra={"example": {
        "thread_id": THREAD, "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0"}}})


class ValidateRequest(BaseModel):
    thread_id: Id
    target: Target
    inputs: Dict[str, Any] = Field(default_factory=dict, description="Galaxy's run format: '|'-joined paths, files as {src, id}")
    parameters: Dict[str, Any] = Field(default_factory=dict, description="A workflow's runtime settings by step; {} for a tool")

    model_config = ConfigDict(json_schema_extra={"example": {
        "thread_id": THREAD, "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0"},
        "inputs": {"single_paired|single_paired_selector": "paired",
                   "single_paired|in1": {"src": "hda", "id": "f2db41e1fa331b3e"},
                   "single_paired|in2": {"src": "hda", "id": "a7c3c7d2b8a64e1f"},
                   "filter_options|length_required": 30},
        "parameters": {}}})


class RunRequest(ValidateRequest):
    proposal_id: Id
    client_request_id: str = Field(..., min_length=1, max_length=128, description="Same id on a retry returns the stored run")

    model_config = ConfigDict(json_schema_extra={"example": {
        "thread_id": THREAD, "proposal_id": "prop_8", "client_request_id": "c2a8f4e1-7b3d-4d6a-8e5f-1a9b0c3d7e62",
        "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0"},
        "inputs": {"single_paired|single_paired_selector": "paired",
                   "single_paired|in1": {"src": "hda", "id": "f2db41e1fa331b3e"},
                   "single_paired|in2": {"src": "hda", "id": "a7c3c7d2b8a64e1f"},
                   "filter_options|length_required": 30},
        "parameters": {}}})


class LinkRequest(ValidateRequest):
    proposal_id: Id

    model_config = ConfigDict(json_schema_extra={"example": {
        "thread_id": THREAD, "proposal_id": "prop_8",
        "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0"},
        "inputs": {"single_paired|in1": {"src": "hda", "id": "f2db41e1fa331b3e"},
                   "filter_options|length_required": 30},
        "parameters": {}}})


# ---------------------------------------------------------------- responses (documentation of the contract)

class Problem(BaseModel):
    detail: Any = Field(..., description="FastAPI's error body; for 422, Galaxy's message per path")


class TargetOut(BaseModel):
    type: Literal["tool", "workflow"]
    id: str
    version: Optional[str] = None
    name: Optional[str] = None


class SearchItem(BaseModel):
    type: Literal["tool", "workflow"]
    id: str
    version: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None


class SearchList(BaseModel):
    items: List[SearchItem]
    next_cursor: Optional[str] = None


class FileMatch(BaseModel):
    src: Literal["hda", "hdca"]
    id: str
    name: Optional[str] = None
    hid: Optional[int] = None


class InputDescription(BaseModel):
    path: str = Field(..., description="Galaxy's run-format key, e.g. single_paired|in1")
    label: str
    type: str = Field(..., description="Galaxy's input type: data, data_collection, select, integer, text, boolean, repeat …")
    optional: Optional[bool] = None
    default: Any = None
    options: Optional[List[Any]] = None
    formats: Optional[List[str]] = None
    collection_types: Optional[List[str]] = None
    matches: Optional[List[FileMatch]] = Field(None, description="The thread's files Galaxy offers for this input")
    when: Optional[Dict[str, Any]] = Field(None, description="Applies only when these choices are made")
    selector: Optional[bool] = Field(None, description="This input is a conditional's choice")
    section: Optional[str] = Field(None, description="The section Galaxy groups it under (full description)")
    min: Optional[int] = None
    max: Optional[int] = None
    multiple: Optional[bool] = None

    model_config = ConfigDict(extra="allow")


class Rule(BaseModel):
    id: str = Field(..., description="The rule's first input path; validate's errors and warnings are keyed by it")
    needs_one_of: List[str] = Field(..., description="Input paths of which at least one should be set before a run")
    label: str = Field(..., description="The settings' labels, to name them in a question")
    when: Optional[Dict[str, Any]] = Field(None, description="Applies only when these choices are made")
    tests: int = Field(..., description="How many of the tool's tests back the rule")
    enforced: bool = Field(..., description="Backed by 2+ tests and naming 2+ settings: an empty rule fails "
                                            "validate and a run with it is refused with 422. Otherwise only a warning")

    model_config = ConfigDict(json_schema_extra={"example": {
        "id": "limits|min_length", "needs_one_of": ["limits|min_length", "limits|max_length", "changes|trim"],
        "label": "Minimum length, Maximum length, Trim ends", "tests": 3, "enforced": True}})


class Description(BaseModel):
    target: TargetOut
    inputs: List[InputDescription]
    all_count: int = Field(..., description="Every setting the tool or workflow has")
    rules: Optional[List[Rule]] = Field(None, description=(
        "Tools only. Groups of optional settings the tool's own tests show it needs at least one of "
        "(Galaxy's form marks each optional), anywhere in the form. Their inputs are kept in the trimmed "
        "description. Validate lists the empty ones in rules_failed; an empty enforced rule is refused with 422."))

    model_config = ConfigDict(json_schema_extra={"example": {
        "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0", "name": "fastp"},
        "inputs": [
            {"path": "single_paired|single_paired_selector", "label": "Single-end or paired reads", "type": "select",
             "options": ["single", "paired", "paired_collection"], "default": "single", "selector": True},
            {"path": "single_paired|in1", "label": "Input 1", "type": "data", "formats": ["fastqsanger", "fastqsanger.gz"],
             "matches": [{"src": "hda", "id": "f2db41e1fa331b3e", "name": "reads_R1.fastq.gz", "hid": 1}]},
            {"path": "single_paired|in2", "label": "Input 2", "type": "data", "formats": ["fastqsanger", "fastqsanger.gz"],
             "when": {"single_paired|single_paired_selector": "paired"}}],
        "all_count": 41, "rules": []}})


class Validation(BaseModel):
    valid: bool
    errors: Dict[str, str] = Field(..., description="Per input path; includes 'Still uploading' for files not ready yet")
    warnings: Dict[str, str] = Field(default_factory=dict, description=(
        "Always empty for workflows. Rules a tool's tests suggest but too weakly to enforce, keyed by rule id; the run may fail "
        "in Galaxy but is not refused"))
    rules_failed: List[Rule] = Field(default_factory=list, description=(
        "Always empty for workflows. Every rule the inputs leave empty, enforced or not, in describe's rules "
        "shape; use it rather than parsing error keys"))

    model_config = ConfigDict(json_schema_extra={"example": {"valid": False, "errors": {"single_paired|in2": "Still uploading"}}})


class ThreadFile(BaseModel):
    src: Literal["hda", "hdca"]
    id: str
    name: Optional[str] = None
    hid: Optional[int] = None
    state: Optional[str] = None
    format: Optional[str] = None
    genome_build: Optional[str] = Field(None, description="Galaxy's genome build (dbkey), e.g. hg38; null when unset "
                                                          "and for collections")
    collection_type: Optional[str] = None


class ThreadFiles(BaseModel):
    items: List[ThreadFile]
    next_cursor: Optional[str] = None


class Progress(BaseModel):
    jobs_done: int
    jobs_total: int
    steps_done: int
    steps_total: int


class RunOutput(BaseModel):
    id: str
    name: Optional[str] = None
    format: Optional[str] = None


class RunError(BaseModel):
    step: Optional[str] = Field(None, description="null for a tool")
    message: str


class Run(BaseModel):
    id: str
    thread_id: str
    proposal_id: str
    client_request_id: str
    target: TargetOut
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    galaxy_state: Optional[str] = Field(None, description="Galaxy's own state, e.g. new, running, ok, paused")
    progress: Optional[Progress] = None
    history_id: Optional[str] = None
    outputs: List[RunOutput] = []
    error: Optional[RunError] = None
    created_at: str
    updated_at: str

    model_config = ConfigDict(json_schema_extra={"example": {
        "id": "run_31", "thread_id": THREAD, "proposal_id": "prop_8",
        "client_request_id": "c2a8f4e1-7b3d-4d6a-8e5f-1a9b0c3d7e62",
        "target": {"type": "tool", "id": FASTP, "version": "1.3.7+galaxy0", "name": "fastp"},
        "status": "completed", "galaxy_state": "ok",
        "progress": {"jobs_done": 1, "jobs_total": 1, "steps_done": 1, "steps_total": 1},
        "history_id": "1cd8e2f6b131e891",
        "outputs": [{"id": "d2a6e7f1b0c94a58", "name": "fastp report (HTML)", "format": "html"}],
        "error": None, "created_at": "2026-10-09T10:14:00Z", "updated_at": "2026-10-09T10:21:40Z"}})


class RunList(BaseModel):
    items: List[Run]
    next_cursor: Optional[str] = None


class GalaxyFile(BaseModel):
    """A dataset or collection in one of the user's thread histories, in the item shape the file service checks."""
    src: Literal["hda", "hdca"] = Field(..., description="hda for a dataset, hdca for a collection")
    id: str = Field(..., description="Dataset or collection id; download a dataset with /v1/datasets/{id}/download")
    name: Optional[str] = None
    hid: Optional[int] = Field(None, description="Its number in the thread's history")
    state: Optional[str] = Field(None, description="Galaxy's state (ok, queued, running, error, ...)")
    format: Optional[str] = Field(None, description="Datasets: Galaxy's extension, \"auto\" while Galaxy is still detecting it")
    genome_build: Optional[str] = Field(None, description="Datasets: the genome build, null when not set")
    collection_type: Optional[str] = Field(None, description="Collections: list, paired, list:paired, ...")
    thread_id: str = Field(..., description="The thread whose history holds it (letters, digits, - and _, 1-256 chars)")
    run_id: Optional[str] = Field(None, description="The run that made it; null for uploads, imports and anything else")
    created_at: Optional[str] = Field(None, description="When Galaxy made it")


class GalaxyFileList(BaseModel):
    items: List[GalaxyFile]
    next_cursor: Optional[str] = Field(None, description="Pass as cursor for the next page; null on the last page")

    model_config = ConfigDict(json_schema_extra={"example": {"items": [{
        "src": "hda", "id": "d2a6e7f1b0c94a58", "name": "fastp report (HTML)", "hid": 4, "state": "ok", "format": "html",
        "genome_build": None, "thread_id": THREAD, "run_id": "run_31", "created_at": "2026-10-09T10:14:00.512338"}],
        "next_cursor": None}})


class Link(BaseModel):
    url: str
    kind: Literal["tool_form", "rerun", "workflow_landing"]
    not_carried: List[str] = Field(..., description="Paths the link can't hold; the details panel marks them 'Set in Galaxy'")


class ImportRequest(BaseModel):
    """What the file service sends to deliver a file by link."""
    thread_id: Id
    url: str = Field(..., max_length=4096, pattern=r"^https?://\S+$",
                     description="A link Galaxy can fetch from; it carries a token, so it is never logged or stored")
    name: str = Field(..., min_length=1, max_length=255)
    deferred: bool = Field(True, description="Galaxy keeps only the link and fetches the bytes when a job needs them")
    client_request_id: Id = Field(..., description="Same id, same dataset: a retry never makes a second one")
    sha256: Optional[str] = Field(None, pattern=r"^[0-9a-fA-F]{64}$", description="Galaxy checks each download against it")
    format: Optional[str] = Field(None, pattern=r"^[A-Za-z0-9_.\-]{1,64}$",
                                  description="Galaxy format, e.g. tabular; Galaxy guesses from the name when left out")

    model_config = ConfigDict(json_schema_extra={"example": {
        "thread_id": THREAD, "url": "http://127.0.0.1:18800/v1/links/<token>/sample.tsv", "name": "sample.tsv",
        "deferred": True, "client_request_id": "d_5f1c0e9a2b7d4c3e8a6f1b2c3d4e5f60",
        "sha256": "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08", "format": "tabular"}})


class ImportedDataset(BaseModel):
    id: str
    name: str
    state: Optional[str] = Field(None, description="'deferred' until a job needs it, as Galaxy reports it")
    format: str = Field(..., description="The given format, Galaxy's guess, or 'auto'")
    history_id: str

    model_config = ConfigDict(json_schema_extra={"example": {
        "id": "f2db41e1fa331b3e", "name": "sample.tsv", "state": "deferred", "format": "tabular",
        "history_id": "1cd8e2f6b131e891"}})


class Dataset(BaseModel):
    id: str
    name: str
    format: str = Field(..., description="'auto' until Galaxy detects the type")
    size: int
    state: str = Field(..., description="queued, running, ok or error: the upload is a Galaxy job")
    history_id: str
    created_at: str

    model_config = ConfigDict(json_schema_extra={"example": {
        "id": "f2db41e1fa331b3e", "name": "reads_R1.fastq.gz", "format": "fastqsanger.gz", "size": 1288490188,
        "state": "queued", "history_id": "1cd8e2f6b131e891", "created_at": "2026-10-09T10:02:00Z"}})


# ---------------------------------------------------------------- ToolShed search (tools not yet installed)

class ToolShedRepository(BaseModel):
    owner: str
    name: str
    description: str
    changeset_revision: Optional[str] = Field(..., description="Latest installable revision; null when none is")
    tool_ids: List[str] = Field(..., description="Full ToolShed ids of that revision's tools")
    installed: bool = Field(..., description="The latest installable revision (changeset_revision) is installed "
                                             "on this Galaxy, so tool_ids can be run")
    installed_revision: Optional[str] = Field(..., description="The newest revision installed on this Galaxy, maybe "
                                                               "older than changeset_revision; null when none is")


class ToolShedSearchList(BaseModel):
    items: List[ToolShedRepository]

    model_config = ConfigDict(json_schema_extra={"example": {"items": [{
        "owner": "iuc", "name": "fastp", "description": "Fast all-in-one preprocessing for FASTQ files",
        "changeset_revision": "bca43867b6f4", "tool_ids": ["toolshed.g2.bx.psu.edu/repos/iuc/fastp/fastp/1.4.0+galaxy1"],
        "installed": False, "installed_revision": "4990e6f1348f"}]}})


# ---------------------------------------------------------------- ToolShed installs

class InstallRequest(BaseModel):
    owner: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.\-]+$")
    name: str = Field(..., min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.\-]+$")
    changeset_revision: Optional[str] = Field(None, pattern=r"^[0-9a-f]{12,40}$",
                                              description="Defaults to the newest installable revision")
    client_request_id: str = Field(..., min_length=1, max_length=128, description="Same id on a retry returns the stored install")
    tool_shed: str = Field("toolshed.g2.bx.psu.edu", max_length=256, description="Only the main ToolShed is accepted")

    model_config = ConfigDict(json_schema_extra={"example": {
        "owner": "iuc", "name": "fastp", "changeset_revision": "e6bf0b6e0ad4",
        "client_request_id": "b7e1c9d2-3f4a-4b5c-8d6e-7f8091a2b3c4"}})


class InstalledTool(BaseModel):
    id: str
    version: Optional[str] = None


class Install(BaseModel):
    id: str
    tool_shed: str
    owner: str
    name: str
    changeset_revision: str
    status: Literal["installing", "installed", "failed"]
    tools: List[InstalledTool] = Field(..., description="Once installed: ready for /describe and /runs")
    error: Optional[str] = None
    created_at: str
    updated_at: str

    model_config = ConfigDict(json_schema_extra={"example": {
        "id": "install_3f9a1c2b7d4e", "tool_shed": "toolshed.g2.bx.psu.edu", "owner": "iuc", "name": "fastp",
        "changeset_revision": "e6bf0b6e0ad4", "status": "installed",
        "tools": [{"id": FASTP, "version": "1.3.7+galaxy0"}], "error": None,
        "created_at": "2026-10-09T10:02:00Z", "updated_at": "2026-10-09T10:09:30Z"}})
