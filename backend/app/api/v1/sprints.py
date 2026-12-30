"""Sprint API endpoints."""

import csv
import io
import logging
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.agent import ProposalResponse
from app.database import get_db
from app.schemas.sprint import (
    SprintBurndown,
    SprintCreate,
    SprintListResponse,
    SprintResponse,
    SprintUpdate,
    SprintWithStats,
    TaskToSprintRequest,
)
from app.schemas.task import TaskListResponse, TaskResponse
from app.services.confidence_service import ConfidenceService
from app.services.forecast_service import forecast
from app.services.sprint_service import (
    PendingReleaseNotesError,
    PendingRetroError,
    PendingScopeCutError,
    SprintNotFoundError,
    SprintService,
)

router = APIRouter(prefix="/sprints", tags=["sprints"])
logger = logging.getLogger(__name__)


@router.get("", response_model=SprintListResponse)
async def list_sprints(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1),
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> SprintListResponse:
    """List all sprints with optional filtering."""
    service = SprintService(db)
    sprints, total = await service.list_sprints(skip=skip, limit=limit, status=status)

    return SprintListResponse(
        sprints=[SprintResponse.model_validate(s) for s in sprints],
        total=total,
    )


@router.post("", response_model=SprintResponse, status_code=status.HTTP_201_CREATED)
async def create_sprint(
    data: SprintCreate,
    db: AsyncSession = Depends(get_db),
) -> SprintResponse:
    """Create a new sprint (end date defaults to a two-week window)."""
    if data.end_date is not None and data.end_date < data.start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="End date must be after start date",
        )

    service = SprintService(db)
    sprint = await service.create_sprint(data)
    await db.commit()

    return SprintResponse.model_validate(sprint)


@router.get("/active", response_model=SprintWithStats | None)
async def get_active_sprint(
    db: AsyncSession = Depends(get_db),
) -> SprintWithStats | None:
    """Get the currently active sprint with statistics."""
    service = SprintService(db)
    sprint = await service.get_active_sprint()

    if sprint is None:
        return None

    return await service.get_sprint_with_stats(sprint.id)


@router.get("/{sprint_id}", response_model=SprintWithStats)
async def get_sprint(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SprintWithStats:
    """Get sprint by ID with statistics."""
    service = SprintService(db)
    try:
        return await service.get_sprint_with_stats(sprint_id)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.patch("/{sprint_id}", response_model=SprintResponse)
async def update_sprint(
    sprint_id: UUID,
    data: SprintUpdate,
    db: AsyncSession = Depends(get_db),
) -> SprintResponse:
    """Update a sprint — everything but the status."""
    if data.status is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Status is not editable here — use activate or complete.",
        )

    service = SprintService(db)
    try:
        sprint = await service.update_sprint(sprint_id, data)
        await db.commit()
        return SprintResponse.model_validate(sprint)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.delete("/{sprint_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_sprint(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> None:
    """Delete a sprint."""
    service = SprintService(db)
    try:
        await service.delete_sprint(sprint_id)
        await db.commit()
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.post("/{sprint_id}/activate", response_model=SprintResponse)
async def activate_sprint(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SprintResponse:
    """Activate a sprint (change from planning to active)."""
    service = SprintService(db)
    try:
        sprint = await service.activate_sprint(sprint_id)
        await db.commit()
        return SprintResponse.model_validate(sprint)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post("/{sprint_id}/complete", response_model=SprintResponse)
async def complete_sprint(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SprintResponse:
    """Complete a sprint (snapshots today, then calculates velocity).

    The beat job snapshots active sprints only, so a sprint completed this
    morning would end its burndown a point short without this. Taken here, not
    in the service: confidence_service imports SprintService — the other
    direction is a cycle.
    """
    await ConfidenceService(db).snapshot_sprint(str(sprint_id))
    service = SprintService(db)
    try:
        sprint = await service.complete_sprint(sprint_id)
        await db.commit()
        return SprintResponse.model_validate(sprint)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post("/{sprint_id}/cancel", response_model=SprintResponse)
async def cancel_sprint(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SprintResponse:
    """Cancel a sprint that never completed (planning or active).

    Today's burndown point is taken first when the sprint was active, for the
    reason ``complete`` takes it — and here, not in the service, for the same
    import-cycle reason. Open items stay in the sprint; the tracker's iteration
    is left alone.
    """
    service = SprintService(db)
    try:
        sprint = await service.get_sprint(sprint_id)
        if sprint.status == "active":
            await ConfidenceService(db).snapshot_sprint(str(sprint_id))
        sprint = await service.cancel_sprint(sprint_id)
        await db.commit()
        return SprintResponse.model_validate(sprint)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )


@router.post(
    "/{sprint_id}/release-notes",
    response_model=ProposalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def draft_release_notes(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> ProposalResponse:
    """Draft release notes from a sprint's done work → pending_review proposal."""
    service = SprintService(db)
    try:
        proposal = await service.draft_release_notes(sprint_id)
        await db.commit()
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except PendingReleaseNotesError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        )
    return ProposalResponse.model_validate(proposal, from_attributes=True)


@router.post(
    "/{sprint_id}/retro",
    response_model=ProposalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def draft_retro(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> ProposalResponse:
    """Draft a sprint retro digest → pending_review proposal (sprint must be completed)."""
    service = SprintService(db)
    try:
        proposal = await service.draft_retro(sprint_id)
        await db.commit()
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except PendingRetroError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return ProposalResponse.model_validate(proposal, from_attributes=True)


@router.post(
    "/{sprint_id}/scope-cut",
    response_model=ProposalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def draft_scope_cut(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> ProposalResponse:
    """Draft a scope-cut proposal → pending_review (active sprint over SCOPE_CREEP_THRESHOLD)."""
    service = SprintService(db)
    try:
        proposal = await service.draft_scope_cut(sprint_id)
        await db.commit()
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )
    except PendingScopeCutError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return ProposalResponse.model_validate(proposal, from_attributes=True)


@router.get("/{sprint_id}/tasks", response_model=TaskListResponse)
async def get_sprint_tasks(
    sprint_id: UUID,
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
) -> TaskListResponse:
    """Get all tasks in a sprint."""
    service = SprintService(db)
    try:
        tasks = await service.get_sprint_tasks(sprint_id, status=status)
        return TaskListResponse(
            tasks=[TaskResponse.model_validate(t) for t in tasks],
            total=len(tasks),
        )
    except SprintNotFoundError:
        # The `status` query param shadows fastapi.status inside this function.
        raise HTTPException(status_code=404, detail=f"Sprint not found: {sprint_id}")


@router.post("/{sprint_id}/tasks", response_model=TaskListResponse)
async def add_tasks_to_sprint(
    sprint_id: UUID,
    data: TaskToSprintRequest,
    db: AsyncSession = Depends(get_db),
) -> TaskListResponse:
    """Add tasks to a sprint."""
    service = SprintService(db)
    try:
        tasks = await service.add_tasks_to_sprint(sprint_id, data.task_ids)
        await db.commit()
        return TaskListResponse(
            tasks=[TaskResponse.model_validate(t) for t in tasks],
            total=len(tasks),
        )
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.delete("/{sprint_id}/tasks", response_model=TaskListResponse)
async def remove_tasks_from_sprint(
    sprint_id: UUID,
    data: TaskToSprintRequest,
    db: AsyncSession = Depends(get_db),
) -> TaskListResponse:
    """Remove tasks from a sprint (move back to backlog)."""
    service = SprintService(db)
    try:
        tasks = await service.remove_tasks_from_sprint(sprint_id, data.task_ids)
        await db.commit()
        return TaskListResponse(
            tasks=[TaskResponse.model_validate(t) for t in tasks],
            total=len(tasks),
        )
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.get("/{sprint_id}/forecast")
async def get_sprint_forecast(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Monte Carlo completion forecast: p50/p85 days-to-done + on-time odds."""
    try:
        return await forecast(db, sprint_id)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.get("/{sprint_id}/burndown", response_model=SprintBurndown)
async def get_sprint_burndown(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> SprintBurndown:
    """Get burndown chart data for a sprint."""
    service = SprintService(db)
    try:
        return await service.get_burndown(sprint_id)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )


@router.get("/{sprint_id}/export.csv")
async def export_sprint_csv(
    sprint_id: UUID,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the sprint's work items as CSV (spreadsheet-friendly).

    Header and row order must stay in sync — pinned by test_export_csv.
    """
    service = SprintService(db)
    try:
        tasks = await service.get_sprint_tasks(sprint_id)
    except SprintNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Sprint not found: {sprint_id}",
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "external_id",
            "title",
            "work_item_type",
            "status",
            "assignee",
            "story_points",
            "estimated_hours",
            "priority",
            "technology",
        ]
    )
    for t in tasks:
        writer.writerow(
            [
                t.external_id,
                t.title,
                t.work_item_type,
                t.status,
                t.assignee.name if t.assignee else "",
                t.story_points,
                t.estimated_hours,
                t.priority,
                t.technology,
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="sprint-{sprint_id}.csv"'
        },
    )
