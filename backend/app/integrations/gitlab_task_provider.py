"""GitLab Issues task provider (REST v4) — gitlab.com or self-managed.

Maps the generic TaskProvider contract onto a GitLab project's issues:

- external_id        -> issue ``iid`` (as str) — the id ``/projects/:id/issues/:iid`` takes
- sprint             -> milestone (title = sprint name, path = "gl:<project>#<milestone iid>"),
                        carrying the milestone's real start / due dates
- board status       -> state closed == done; else the GitHub ``board:*`` label grammar
                        (first match wins); an open issue with none == todo. Scoped
                        ``workflow::*`` labels are Premium-only, so one grammar serves both.
- priority           -> ``priority:low|medium|high|critical`` label (default medium)
- work item type     -> ``type:bug`` / ``type::bug`` / ``bug`` label (a GitLab default), else "Issue"
- story points       -> ``weight`` (Premium / Ultimate; None on Free)
- estimated hours    -> ``estimate:<n>h`` label, else ``time_stats.time_estimate`` in whole hours
- assignee           -> first of ``assignees`` (fallback ``assignee``): ``name`` / ``id``
- area/project       -> project_name is the leaf of the project path (``acme/payments`` -> ``payments``)

Write side (issue #172): ``create_task`` opens an issue, ``update_task`` PUTs
title / description (criteria as a ``## Acceptance criteria`` section), the
recomputed label string, ``state_event`` only when the done boundary is crossed,
``assignee_id`` through ``members/all`` and the milestone by its exact title.
``read_only`` (the factory passes ``not PUSH_ENABLED``) refuses before any I/O.
"""

import asyncio
import logging
import urllib.parse
from collections.abc import Sequence
from datetime import date, datetime
from typing import Any, Literal, TypeVar

import httpx

from app.integrations.task_provider import (
    ExternalSprint,
    ExternalTask,
    ExternalTaskCreate,
    ExternalTaskUpdate,
    ExternalTeamMember,
    RateLimitError,
    ReadOnlyProviderError,
    TaskPage,
    TaskProvider,
    TaskProviderTimeoutError,
)

logger = logging.getLogger(__name__)

# The GitHub label grammar, so a team moving cards from plain GitLab learns one
# thing across two trackers. Order matters: first match wins.
_Status = Literal["backlog", "todo", "in_progress", "review"]
_STATUS_LABELS: list[tuple[str, _Status]] = [
    ("board:backlog", "backlog"),
    ("board:in-progress", "in_progress"),
    ("board:review", "review"),
]
_PRIORITY_LABELS: list[tuple[str, Literal["low", "medium", "high", "critical"]]] = [
    ("priority:critical", "critical"),
    ("priority:high", "high"),
    ("priority:medium", "medium"),
    ("priority:low", "low"),
]
_TYPE_LABELS = [("type:bug", "Bug"), ("type::bug", "Bug"), ("bug", "Bug")]

_Mapped = TypeVar("_Mapped")


def _first(items: list | None) -> dict | None:
    return items[0] if items else None


def _labeled(labels: list[str], table: Sequence[tuple[str, _Mapped]], default: _Mapped) -> _Mapped:
    """The first table entry whose label is on the issue, else ``default``."""
    return next((mapped for label, mapped in table if label in labels), default)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _parse_date(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


class GitLabTaskProvider(TaskProvider):
    """TaskProvider backed by GitLab Issues (REST v4), cloud or self-managed."""

    def __init__(
        self, url: str, project: str, token: str, read_only: bool = False, timeout: float = 20.0
    ):
        # "group/project" or a numeric id — anything else 404s mid-sync otherwise.
        if "/" not in project and not project.isdigit():
            raise ValueError(
                f"gitlab provider needs project as 'group/project' or a numeric id, got {project!r}"
            )
        self.project = project
        self.token = token
        self.read_only = read_only
        self.timeout = timeout
        self.base_url = url.rstrip("/") + "/api/v4"
        # A namespaced path has to arrive encoded (acme%2Fpayments) or the route 404s.
        self._project = project if project.isdigit() else urllib.parse.quote(project, safe="")

    # -- plumbing ---------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self.base_url,
            headers={"PRIVATE-TOKEN": self.token},
            timeout=self.timeout,
        )

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        # ponytail: one retry with backoff on 5xx; a real retry queue belongs
        # to the sync job, not the provider.
        for attempt in range(2):
            try:
                async with self._client() as client:
                    resp = await client.request(method, path, **kwargs)
            except httpx.TimeoutException as exc:
                raise TaskProviderTimeoutError(str(exc)) from exc
            if resp.status_code == 429:
                try:
                    wait = max(1, int(resp.headers.get("Retry-After") or 60))
                except ValueError:
                    wait = 60
                raise RateLimitError("GitLab rate limit exceeded", retry_after=wait)
            if resp.status_code < 500 or attempt == 1:
                return resp
            await asyncio.sleep(1.5)
        raise AssertionError("unreachable: loop returns on attempt 2")

    # -- mapping ----------------------------------------------------------

    def _map_issue(self, issue: dict) -> ExternalTask:
        labels = [str(lab).strip().lower() for lab in issue.get("labels") or []]
        status: _Status | Literal["done"] = _labeled(labels, _STATUS_LABELS, "todo")
        if issue.get("state") == "closed":
            status = "done"
        priority: Literal["low", "medium", "high", "critical"] = _labeled(labels, _PRIORITY_LABELS, "medium")
        work_item_type = _labeled(labels, _TYPE_LABELS, "Issue")

        hours = None
        for label in labels:
            if label.startswith("estimate:") and label.endswith("h"):
                digits = label[len("estimate:"):-1]
                if digits.isdigit():
                    hours = int(digits)
                    break
        if hours is None:
            seconds = (issue.get("time_stats") or {}).get("time_estimate") or 0
            hours = round(seconds / 3600) or None

        assignee = _first(issue.get("assignees")) or issue.get("assignee")
        milestone = issue.get("milestone")

        return ExternalTask(
            external_id=str(issue["iid"]),
            title=issue["title"],
            area_path=None,
            project_name=self.project.rsplit("/", 1)[-1],
            iteration_path=(f"gl:{self.project}#{milestone['iid']}" if milestone else None),
            sprint_name=(milestone["title"] if milestone else None),
            work_item_type=work_item_type,
            description=issue.get("description"),
            acceptance_criteria=None,  # GitLab has no separate field; AC live in the description
            status=status,
            priority=priority,
            assignee_name=((assignee.get("name") or assignee.get("username")) if assignee else None),
            assignee_external_id=(str(assignee["id"]) if assignee else None),
            story_points=issue.get("weight"),
            estimated_hours=hours,
            external_state=issue["state"],
            state_changed_at=_parse_iso(issue.get("closed_at") or issue.get("updated_at")),
            external_changed_at=_parse_iso(issue.get("updated_at")),
            external_created_at=_parse_iso(issue.get("created_at")),
            tags=",".join(labels) or None,
        )

    # -- read side --------------------------------------------------------

    async def list_tasks(self, page: int = 1, page_size: int = 50) -> TaskPage:
        resp = await self._request(
            "GET",
            f"/projects/{self._project}/issues",
            # scope=all: the project endpoint defaults to it, the global one to
            # created_by_me — pass it so the board can never become "my issues".
            params={
                "state": "all", "scope": "all", "order_by": "updated_at", "sort": "desc",
                "page": page, "per_page": page_size,
            },
        )
        resp.raise_for_status()
        raw = resp.json()
        return TaskPage(
            items=[self._map_issue(i) for i in raw],
            total=len(raw),  # GitLab withholds the count headers past the offset limit
            page=page,
            page_size=page_size,
            # x-next-page is absent (or empty) on the last page; a full page
            # without the header asks once more, the GitHub way.
            has_more=bool(resp.headers.get("x-next-page")) or len(raw) == page_size,
        )

    async def get_task(self, external_id: str) -> ExternalTask | None:
        resp = await self._request("GET", f"/projects/{self._project}/issues/{external_id}")
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return self._map_issue(resp.json())

    async def sync_tasks(self) -> list[ExternalTask]:
        out: list[ExternalTask] = []
        page = 1
        while True:
            task_page = await self.list_tasks(page=page, page_size=100)  # GitLab's maximum
            out.extend(task_page.items)
            if not task_page.has_more:
                return out
            page += 1

    async def list_sprints(self) -> list[ExternalSprint]:
        # No state filter: it takes only active / closed, and velocity needs past sprints.
        resp = await self._request(
            "GET", f"/projects/{self._project}/milestones", params={"per_page": 100}
        )
        resp.raise_for_status()
        return [
            ExternalSprint(
                name=m["title"],
                path=f"gl:{self.project}#{m['iid']}",
                start_date=_parse_date(m.get("start_date")),
                end_date=_parse_date(m.get("due_date")),
            )
            for m in resp.json()
        ]

    async def list_team_members(self) -> list[ExternalTeamMember]:
        # members/all includes inherited group members.
        resp = await self._request(
            "GET", f"/projects/{self._project}/members/all", params={"per_page": 100}
        )
        if resp.status_code == 403:
            logger.warning("members forbidden; team import skipped")
            return []
        resp.raise_for_status()
        return [
            ExternalTeamMember(
                external_id=str(m["id"]),
                name=m["name"],
                unique_name=m["username"],
                email=m.get("email") or None,
            )
            for m in resp.json()
        ]

    # -- write side -------------------------------------------------------

    def _check_writable(self) -> None:
        if self.read_only:
            raise ReadOnlyProviderError(
                "GitLab provider is read-only (PUSH_ENABLED off); refusing to create/update issues"
            )

    @staticmethod
    def _labels_for_status(status: str) -> list[str]:
        # todo and done carry no label: an open issue with none is todo, closed is done.
        return {
            "backlog": ["board:backlog"],
            "in_progress": ["board:in-progress"],
            "review": ["board:review"],
        }.get(status, [])

    async def _assignee_id(self, name: str) -> int:
        """GitLab assigns by user id; the member list (inherited included) names them."""
        for m in await self.list_team_members():
            if name.lower() in (m.name.lower(), (m.unique_name or "").lower()):
                return int(m.external_id)
        raise ValueError(f"no GitLab member named {name!r} in {self.project}")

    async def create_task(self, task: ExternalTaskCreate) -> ExternalTask:
        self._check_writable()
        labels = self._labels_for_status(task.status) + [f"priority:{task.priority}"]
        if task.estimated_hours:
            labels.append(f"estimate:{task.estimated_hours}h")
        body = task.description or ""
        if task.acceptance_criteria:
            body += f"\n\n## Acceptance criteria\n{task.acceptance_criteria}"
        payload: dict[str, Any] = {
            "title": task.title,
            "description": body or None,
            "labels": ",".join(labels),
        }
        if task.assignee_name:
            payload["assignee_id"] = await self._assignee_id(task.assignee_name)
        resp = await self._request("POST", f"/projects/{self._project}/issues", json=payload)
        resp.raise_for_status()
        return self._map_issue(resp.json())

    async def update_task(self, external_id: str, changes: ExternalTaskUpdate) -> ExternalTask:
        self._check_writable()
        current = await self.get_task(external_id)
        if current is None:
            raise ValueError(f"issue !{external_id} not found in {self.project}")

        payload: dict[str, Any] = {}
        if changes.title is not None:
            payload["title"] = changes.title
        if changes.description is not None:
            payload["description"] = changes.description
            # Criteria live in the description (as create_task writes them) — only alongside one.
            if changes.acceptance_criteria:
                payload["description"] += (
                    f"\n\n## Acceptance criteria\n{changes.acceptance_criteria}"
                )
        if changes.assignee_name is not None:
            payload["assignee_id"] = await self._assignee_id(changes.assignee_name)

        # Labels carry priority/estimate/status. Recompute from the current labels so
        # we never clobber unrelated ones (type:, user-added...); GitLab takes one
        # comma-separated string where the GitHub API takes a list.
        if any(f is not None for f in (changes.status, changes.priority, changes.estimated_hours)):
            # Only a crossing of the done boundary is a state event; an open-to-open
            # move (backlog → in-progress) is a label change alone.
            if changes.status == "done" and current.status != "done":
                payload["state_event"] = "close"
            elif (
                changes.status is not None and changes.status != "done" and current.status == "done"
            ):
                payload["state_event"] = "reopen"
            strip = {lab for lab, _ in _STATUS_LABELS} | {lab for lab, _ in _PRIORITY_LABELS}
            keep = [
                lab
                for lab in (current.tags or "").split(",")
                if lab and not lab.startswith("estimate:") and lab not in strip
            ]
            keep += self._labels_for_status(
                changes.status if changes.status is not None else current.status
            )
            keep.append(f"priority:{changes.priority or current.priority}")
            hours = (
                changes.estimated_hours
                if changes.estimated_hours is not None
                else current.estimated_hours
            )
            if hours:
                keep.append(f"estimate:{hours}h")
            payload["labels"] = ",".join(keep)

        if changes.clear_sprint:
            payload["milestone_id"] = 0
        elif changes.sprint_name is not None:
            # The API takes the title (exact, case-sensitive); check it first so a typo
            # reads as a name, not as GitLab's 400.
            # ponytail: list_sprints reads one page of 100; page it past that.
            if changes.sprint_name not in {s.name for s in await self.list_sprints()}:
                raise ValueError(f"no milestone named {changes.sprint_name!r} in {self.project}")
            payload["milestone"] = changes.sprint_name

        resp = await self._request(
            "PUT", f"/projects/{self._project}/issues/{external_id}", json=payload
        )
        resp.raise_for_status()
        return self._map_issue(resp.json())
