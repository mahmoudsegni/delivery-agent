"""Team management service layer."""

import re
from datetime import date, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import team_today
from app.models.member_absence import MemberAbsence
from app.models.team import TeamMember
from app.schemas.team import AbsenceCreate, TeamAbsenceCreate, TeamMemberCreate, TeamMemberUpdate

# Hours of capacity one absent workday removes. Weekends are not workdays.
WORKDAY_HOURS = 8


def count_workdays(start: date, end: date) -> int:
    """Workdays (Mon-Fri) in [start, end], inclusive."""
    days, cursor = 0, start
    while cursor <= end:
        if cursor.weekday() < 5:
            days += 1
        cursor += timedelta(days=1)
    return days


def absent_workdays(absences, sprint_start: date | None, sprint_end: date | None) -> int:
    """Workdays lost to absences inside the sprint window (clipped to it).

    A day counts once however many entries cover it: "Vacation 2-6 Nov" plus
    "Day off 4 Nov" is five workdays off, not six.
    """
    if sprint_start is None or sprint_end is None:
        return 0
    days: set[date] = set()
    for a in absences:
        cursor, end = max(a.starts_on, sprint_start), min(a.ends_on, sprint_end)
        while cursor <= end:
            if cursor.weekday() < 5:
                days.add(cursor)
            cursor += timedelta(days=1)
    return len(days)


def effective_capacity_hours(member: TeamMember, sprint, absences) -> int:
    """Flat capacity minus 8h per absent workday in the sprint, clamped >= 0."""
    absent = absent_workdays(
        absences, getattr(sprint, "start_date", None), getattr(sprint, "end_date", None)
    )
    return max(0, (member.capacity_hours_per_sprint or 0) - WORKDAY_HOURS * absent)


OFF_USAGE = "/off <from> [<to>] [note] — a date is today, tomorrow or YYYY-MM-DD, e.g. /off tomorrow sick"
_OFF_DATE_WORD = re.compile(r"today|tomorrow|\d{4}-\d{2}-\d{2}", re.I)


def _off_date(word: str, today: date) -> date:
    lowered = word.lower()
    if lowered == "today":
        return today
    if lowered == "tomorrow":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(lowered)
    except ValueError:
        raise ValueError(f"'{word}' is not a date. {OFF_USAGE}") from None


def parse_off_args(args: str, today: date) -> tuple[date, date, str]:
    """``/off``'s arguments — ``<from> [<to>] [note]`` — against the team's day.

    Raises ``ValueError`` whose message is the reply (usage, a word that is not
    a date, a start in the past, an end before the start).
    """
    words = args.split(maxsplit=2)
    if not words:
        raise ValueError(OFF_USAGE)
    starts = _off_date(words[0], today)
    if starts < today:
        raise ValueError(f"{starts.isoformat()} is in the past. {OFF_USAGE}")
    ends, note = starts, ""
    if len(words) > 1 and _OFF_DATE_WORD.fullmatch(words[1]):
        ends = _off_date(words[1], today)
        note = words[2] if len(words) > 2 else ""
    elif len(words) > 1:
        note = f"{words[1]} {words[2]}" if len(words) > 2 else words[1]
    if ends < starts:
        raise ValueError(f"The end date is before {starts.isoformat()}. {OFF_USAGE}")
    return starts, ends, note.strip()


def _off_span(starts: date, ends: date) -> str:
    fmt = "%a %d %b"
    return starts.strftime(fmt) if starts == ends else f"{starts.strftime(fmt)} – {ends.strftime(fmt)}"


async def sprint_absences(
    db: AsyncSession, sprint_start: date, sprint_end: date
) -> list[MemberAbsence]:
    """All absences overlapping the sprint window — one query for the whole team."""
    result = await db.execute(
        select(MemberAbsence).where(
            MemberAbsence.starts_on <= sprint_end,
            MemberAbsence.ends_on >= sprint_start,
        )
    )
    return list(result.scalars().all())


def build_ics(sprints, absences) -> str:
    """RFC 5545 feed: sprints + member time off as all-day VEVENTs.

    Pure builder — the endpoint just queries and hands rows in. Stable UIDs
    mean calendar apps update events in place on re-subscribe instead of
    duplicating them. Hand-rolled on purpose: the format is ~30 lines.
    """
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//delivery-agent//team-calendar//EN",
    ]
    for s in sprints:
        lines += _vevent(
            summary=f"Sprint {s.name} ({s.status})",
            uid=f"sprint-{s.id}@delivery-agent",
            start=s.start_date,
            end=s.end_date,
        )
    for a in absences:
        lines += _vevent(
            summary=f"{a.member_name} — time off",
            uid=f"absence-{a.id}@delivery-agent",
            start=a.starts_on,
            end=a.ends_on,
            description=a.note,
        )
    lines.append("END:VCALENDAR")
    # ponytail: fold counts chars, not octets — fine until non-ASCII names
    # push a line past 75 bytes; switch to byte folding if apps complain.
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


def _vevent(summary: str, uid: str, start: date, end: date, description=None) -> list[str]:
    lines = [
        "BEGIN:VEVENT",
        f"SUMMARY:{_escape(summary)}",
        f"DTSTART;VALUE=DATE:{start:%Y%m%d}",
        # RFC 5545 DTEND is exclusive; our dates are inclusive.
        f"DTEND;VALUE=DATE:{end + timedelta(days=1):%Y%m%d}",
        f"UID:{uid}",
    ]
    if description:
        lines.append(f"DESCRIPTION:{_escape(description)}")
    lines.append("END:VEVENT")
    return lines


def _escape(text: str) -> str:
    """Escape RFC 5545 special chars; backslash first so ours aren't doubled."""
    return (
        text.replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\r", "\\n")
        .replace("\n", "\\n")
    )


def _fold(line: str) -> str:
    """RFC 5545 3.1: content lines stay <= 75 chars; continuation starts with a space."""
    if len(line) <= 74:
        return line
    out, rest = line[:74], line[74:]
    while rest:
        out += "\r\n " + rest[:73]
        rest = rest[73:]
    return out


class TeamService:
    """Service class for team member operations."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def list_members(
        self, skip: int = 0, limit: int = 50
    ) -> tuple[list[TeamMember], int]:
        """
        List team members with pagination.

        Args:
            skip: Number of records to skip
            limit: Maximum number of records to return

        Returns:
            Tuple of (list of team members, total count)
        """
        # Get total count
        count_query = select(func.count()).select_from(TeamMember)
        total_result = await self.db.execute(count_query)
        total = total_result.scalar() or 0

        # Get paginated members
        query = select(TeamMember).offset(skip).limit(limit).order_by(TeamMember.name)
        result = await self.db.execute(query)
        members = list(result.scalars().all())

        return members, total

    async def get_member(self, member_id: UUID) -> TeamMember:
        """
        Get a team member by ID.

        Args:
            member_id: UUID of the team member

        Returns:
            TeamMember instance

        Raises:
            HTTPException: 404 if member not found
        """
        query = select(TeamMember).where(TeamMember.id == member_id)
        result = await self.db.execute(query)
        member = result.scalar_one_or_none()

        if member is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Team member with id {member_id} not found",
            )

        return member

    async def create_member(self, data: TeamMemberCreate) -> TeamMember:
        """
        Create a new team member.

        Args:
            data: Team member creation data

        Returns:
            Created TeamMember instance

        Raises:
            HTTPException: 409 if email already exists
        """
        member = TeamMember(**data.model_dump())
        self.db.add(member)

        try:
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Team member with email {data.email} already exists",
            )

        return member

    async def update_member(
        self, member_id: UUID, data: TeamMemberUpdate
    ) -> TeamMember:
        """
        Update a team member with partial data.

        Args:
            member_id: UUID of the team member
            data: Partial update data

        Returns:
            Updated TeamMember instance

        Raises:
            HTTPException: 404 if member not found, 409 if email conflict
        """
        member = await self.get_member(member_id)

        # Apply only provided fields
        update_data = data.model_dump(exclude_unset=True)
        for field, value in update_data.items():
            setattr(member, field, value)

        try:
            await self.db.flush()
        except IntegrityError:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Team member with email {data.email} already exists",
            )

        return member

    async def delete_member(self, member_id: UUID) -> None:
        """
        Delete a team member.

        Args:
            member_id: UUID of the team member

        Raises:
            HTTPException: 404 if member not found
        """
        member = await self.get_member(member_id)
        await self.db.delete(member)
        await self.db.flush()

    async def toggle_availability(self, member_id: UUID) -> TeamMember:
        """
        Toggle a team member's availability status.

        Args:
            member_id: UUID of the team member

        Returns:
            Updated TeamMember instance

        Raises:
            HTTPException: 404 if member not found
        """
        member = await self.get_member(member_id)
        member.is_available = not member.is_available
        await self.db.flush()
        return member

    async def list_absences(
        self,
        member_id: UUID | None = None,
        from_on: date | None = None,
        to_on: date | None = None,
    ) -> list[MemberAbsence]:
        """List absences, optionally narrowed to one member and/or date window."""
        stmt = select(MemberAbsence).order_by(MemberAbsence.starts_on)
        if member_id is not None:
            stmt = stmt.where(MemberAbsence.member_id == member_id)
        if from_on is not None:
            stmt = stmt.where(MemberAbsence.ends_on >= from_on)
        if to_on is not None:
            stmt = stmt.where(MemberAbsence.starts_on <= to_on)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def create_absence(self, member_id: UUID, data: AbsenceCreate) -> MemberAbsence:
        """Record an absence for a member (dates validated by the schema)."""
        await self.get_member(member_id)  # 404 when the member does not exist
        absence = MemberAbsence(member_id=member_id, **data.model_dump())
        self.db.add(absence)
        await self.db.flush()
        return absence

    async def create_team_absence(self, data: TeamAbsenceCreate) -> list[MemberAbsence]:
        """One dated absence per member — a public holiday is N rows, entered once.

        ``member_ids`` omitted means every available member. No dedupe against existing
        rows: ``absent_workdays`` counts an overlapping day once.
        """
        if data.member_ids is None:
            result = await self.db.execute(
                select(TeamMember.id).where(TeamMember.is_available.is_(True))
            )
            member_ids: list[str] | list[UUID] = list(result.scalars().all())
        else:
            result = await self.db.execute(
                select(TeamMember.id).where(TeamMember.id.in_(data.member_ids))
            )
            # The id column hands back str; the request carries UUID objects.
            if set(map(str, result.scalars().all())) != set(map(str, data.member_ids)):
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="One or more team members not found",
                )
            member_ids = data.member_ids
        fields = data.model_dump(exclude={"member_ids"})
        absences = [MemberAbsence(member_id=mid, **fields) for mid in member_ids]
        self.db.add_all(absences)
        await self.db.flush()
        return absences

    async def record_time_off(self, member: TeamMember, args: str) -> str:
        """``/off`` from chat for one member: parse, refuse an exact duplicate, record,
        and when today is inside the range mark the open standup round skipped too —
        otherwise the 09:15 nudge still asks someone who just said they are out."""
        today = team_today()
        try:
            starts, ends, note = parse_off_args(args, today)
        except ValueError as exc:
            return str(exc)
        member_id = UUID(member.id)  # the column type hands ids back as str; the service speaks UUID
        for row in await self.list_absences(member_id=member_id, from_on=starts, to_on=ends):
            if row.starts_on == starts and row.ends_on == ends:
                return f"🗓️ Already on record: {_off_span(starts, ends)}."
        await self.create_absence(
            member_id, AbsenceCreate(starts_on=starts, ends_on=ends, note=note or None)
        )
        await self.db.commit()  # the bot's task session commits nowhere else (mark_member_skipped's habit)
        reply = (
            f"🗓️ Time off recorded: {_off_span(starts, ends)}{f' — {note}' if note else ''}. "
            "Capacity, standup prompts and the morning brief read it."
        )
        if starts <= today <= ends:
            # Inside the function: app.services.__init__ is eager (see DatabaseTools.get_team_capacity).
            from app.services.standup_service import StandupService

            if not (await StandupService(self.db).mark_member_skipped(member, note or "time off")).startswith(
                "No open standup"
            ):
                reply += " Today's standup: skipped, no nudge."
        return reply

    async def delete_absence(self, absence_id: UUID) -> None:
        """Delete an absence.

        Raises:
            HTTPException: 404 if absence not found
        """
        result = await self.db.execute(
            select(MemberAbsence).where(MemberAbsence.id == absence_id)
        )
        absence = result.scalar_one_or_none()
        if absence is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Absence with id {absence_id} not found",
            )
        await self.db.delete(absence)
        await self.db.flush()
