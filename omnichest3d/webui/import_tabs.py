"""The Import page's two tabs, Prepare and Run.

Each tab is an address of its own, so a reload, the Back button and a
bookmark keep it. The page's own address opens the tab of the pipeline
slot's latest job, Prepare when there is none: what the Admin menu's
Import opens, and where a press that redirects to the page lands, an
edit of Prepare's list among them (it needs Prepare's job in the slot).

The slot holds one job at a time (webui/pipeline_jobs.py), so each tab
shows the slot's job only when it is the tab's: Prepare's on the Prepare
tab; a run's, or the server's tidy-up of a run a restart cut off, on the
Run tab.
"""

from __future__ import annotations

from omnichest3d.planning import prepared_list
from omnichest3d.planning.prepared_list import PreparedList

PAGE = "/admin/import"
PREPARE = "/admin/import/prepare"
RUN = "/admin/import/run"

#: Each tab's address, by its name.
ADDRESS = {"prepare": PREPARE, "run": RUN}

#: Each pipeline job's tab, by its action.
TAB_OF_ACTION = {"precheck": "prepare", "run": "run", "tidy": "run"}


def tab_for(path: str, job) -> str:
    """The tab a request for `path` shows: the one it names, or else the
    latest job's."""
    for tab, address in ADDRESS.items():
        if path == address:
            return tab
    return TAB_OF_ACTION.get(job.action, "prepare") if job is not None else "prepare"


def address_of(action: str) -> str:
    """The tab a pipeline job is followed on."""
    return ADDRESS[TAB_OF_ACTION.get(action, "prepare")]


def summary_id(tab: str) -> str:
    """The id of the Summary behind the (i) on a tab's line."""
    return f"pipeline-summary-{tab}"


def summary_tooltip(tab: str, table_html: str, *, oob: bool = False) -> str:
    """The Summary the (i) on a tab's line shows on hover: drawn with
    the panel, and drawn again out of band (`oob`) by an edit of
    Prepare's list that redraws the list whole, since such an edit
    changes its counts."""
    swap = ' hx-swap-oob="true"' if oob else ""
    return f'<span class="help-text pipeline-summary" id="{summary_id(tab)}" role="tooltip"{swap}>{table_html}</span>'


def prepared(job) -> bool:
    """Whether Run… can be pressed: the slot's latest job is a Prepare
    that finished, so its list is on the Prepare tab. Not before the
    first Prepare since the server started, after a stopped or failed
    one, nor after a run, whose downloads left need a Prepare of their
    own."""
    return job is not None and job.action == "precheck" and job.status == "succeeded"


def listed(job) -> PreparedList:
    """What the slot's Prepare listed, in any of its sections, which is
    all a run pressed after it files. Read before the run takes the
    slot; empty with no finished Prepare, which files nothing."""
    return prepared_list.of(job.payload if prepared(job) else None)
