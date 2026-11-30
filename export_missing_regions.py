"""Export outage schedules for regions missing from the svitlobot dataset.

Uses the ua_outages library (github.com/fastiuk/ukraine-energy-monitor) and writes files in
the same shape as the svitlobot dataset, so the Google Apps Script can read both:

    data/index.json                  {"groups": [{"region", "region_name", "group", "file", ...}]}
    data/<region>/<group>.json       {"region", "group", "days": [{"date", "slots", "outages"}]}

Slots: 0 = power on, 1 = off the whole hour, 2 = off the first 30 min, 3 = off the last 30 min.

    python export_missing_regions.py --out data
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

from ua_outages import Fetcher, FetchError, operator
from ua_outages.http import new_session
from ua_outages.models import KYIV, DaySchedule, now_kyiv
from ua_outages.providers import kirovohrad as kiro
from ua_outages.providers.kirovohrad import Kirovohrad

# operator id in ua_outages → (region slug in our files, region name)
REGIONS = {
    "mykolaiv-oe": ("mykolaiv", "Миколаївська область"),
    "sumy-oe": ("sumy", "Сумська область"),
    "kirovohrad-oe": ("kirovohrad", "Кіровоградська область"),
    "volyn-oe": ("volyn", "Волинська область"),
}

# ---------------- Kirovohrad: newer post wording ----------------
# ua_outages v0.7.0 recognises only «…"Укренерго" 30.11.2026 внесено зміни…». Since autumn 2026
# posts start «На 30.11.2026 за розпорядженням НЕК "Укренерго" внесено зміни…». Accept both.
kiro._DAY_RE = re.compile(
    r"(?:Укренерго\W{0,3}\s{0,3}|\bНа\s{1,3})(\d{2})\.(\d{2})\.(\d{4})"
    r"\s{1,3}(буде|внесено|застосування|за\s{1,3}розпорядженням)",
    re.IGNORECASE,
)


class KirovohradChecked(Kirovohrad):
    """Refuses to answer "nothing for today" when today's schedule is on the page but unreadable,
    so a new post wording never turns into a day of zeros."""

    async def fetch(self, http: Fetcher, now: datetime) -> dict[date, DaySchedule]:
        today = now.astimezone(KYIV).date()
        markup = (await http.get(kiro.URL.format(channel=self.channel))).text()
        schedules = await asyncio.to_thread(kiro.parse_channel, markup)
        schedules = {d: s for d, s in schedules.items() if today <= d <= today + timedelta(days=1)}
        if today not in schedules and today.strftime("%d.%m.%Y") in markup and "Черга" in markup:
            raise FetchError(f"{self.name}: today's schedule is posted but could not be read")
        return schedules


# Sources to read instead of the library's defaults, main source first, then fallbacks
SOURCE_OVERRIDES = {
    "kirovohrad-oe": (
        KirovohradChecked("SvitloKropyvnytskyiMisto"),       # main: t.me/s/SvitloKropyvnytskyiMisto
        KirovohradChecked("SvitloOleksandriyskohoRaionu"),   # fallback
    ),
}

# Operators that post a schedule only on days it applies: when they post nothing for today,
# write today as "power on" for every group instead of leaving the region out. A schedule
# posted later for the same day replaces these zeros.
NO_POST_MEANS_NO_OUTAGES = {"kirovohrad-oe"}

# How many past days to keep in each group file
KEEP_DAYS = 7

WEEKDAYS = ["Понеділок", "Вівторок", "Середа", "Четвер", "П'ятниця", "Субота", "Неділя"]

log = logging.getLogger("export")


# ---------------- conversion ----------------

def _minute_of_day(moment: datetime, day: date) -> int:
    """Wall-clock minute of ``moment`` within ``day``, clipped to 0..1440."""
    local = moment.astimezone(KYIV)
    if local.date() < day:
        return 0
    if local.date() > day:
        return 1440
    return local.hour * 60 + local.minute


def day_slots(schedule: DaySchedule, group: str) -> list[int]:
    """24 svitlobot-style slots for one group. Only definite outages count, not "possible" ones."""
    off = [False] * 48  # half-hour cells
    for outage in schedule.groups.get(group, ()):
        if outage.possible:
            continue
        start = _minute_of_day(outage.start, schedule.day)
        end = _minute_of_day(outage.end, schedule.day)
        for cell in range(48):
            lo, hi = cell * 30, cell * 30 + 30
            if min(end, hi) - max(start, lo) >= 15:  # covers at least half of the cell
                off[cell] = True

    slots = []
    for h in range(24):
        first, second = off[2 * h], off[2 * h + 1]
        slots.append(1 if first and second else 2 if first else 3 if second else 0)
    return slots


def slots_to_outages(slots: list[int]) -> list[list[str]]:
    """[["02:00", "07:30"], ...] from 24 slots."""
    cells = []
    for v in slots:
        cells += [v in (1, 2), v in (1, 3)]
    result, start = [], None
    for i, is_off in enumerate(cells + [False]):
        if is_off and start is None:
            start = i
        elif not is_off and start is not None:
            result.append([_hhmm(start * 30), _hhmm(i * 30)])
            start = None
    return result


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


# ---------------- fetching ----------------

async def fetch_operator(session, op_id: str, now: datetime) -> dict[date, DaySchedule] | None:
    """Schedules from the operator's first source that has any (the rest are fallbacks).

    Returns {} when the sources answered but published nothing, None when none answered.
    """
    op = operator(op_id)
    sources = SOURCE_OVERRIDES.get(op_id) or (op.sources if op else ())
    if op is None or not sources:
        log.warning("%s: no sources in ua_outages", op_id)
        return None
    answered = False
    for source in sources:
        try:
            schedules = await source.fetch(Fetcher(session, source.hosts), now)
        except FetchError as e:
            log.warning("%s: %s failed: %s", op_id, source.name, e)
            continue
        except Exception:  # a parser bug in one region must not stop the others
            log.exception("%s: %s crashed", op_id, source.name)
            continue
        answered = True
        log.info("%s: %s → %d day(s)", op_id, source.name, len(schedules))
        if schedules:
            return schedules
    if not answered:
        return None
    if op_id in NO_POST_MEANS_NO_OUTAGES:
        today = now.date()
        log.info("%s: nothing posted for today, writing it as no outages", op_id)
        return {today: DaySchedule(today, None, dict.fromkeys(op.groups, ()))}
    return {}


# ---------------- writing ----------------

def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def export_region(out: Path, region: str, region_name: str,
                  schedules: dict[date, DaySchedule], now: datetime) -> list[dict]:
    """Writes one file per group; returns the index entries."""
    today = now.date()
    groups = sorted({g for s in schedules.values() for g in s.groups},
                    key=lambda g: tuple(int(p) if p.isdigit() else 0 for p in g.split(".")))
    entries = []

    for group in groups:
        rel = f"{region}/{group}.json"
        path = out / rel
        old = read_json(path) or {}
        days = {d["date"]: d for d in old.get("days", []) if isinstance(d, dict) and "date" in d}

        changed = False
        source_updated = None
        for day, schedule in sorted(schedules.items()):
            if group not in schedule.groups:  # unreadable or not mentioned that day: keep old data
                continue
            slots = day_slots(schedule, group)
            new_day = {
                "date": day.isoformat(),
                "weekday": WEEKDAYS[day.weekday()],
                "slots": slots,
                "outages": slots_to_outages(slots),
            }
            if days.get(new_day["date"]) != new_day:
                days[new_day["date"]] = new_day
                changed = True
            if schedule.updated_at and (source_updated is None or schedule.updated_at > source_updated):
                source_updated = schedule.updated_at

        cutoff = (today - timedelta(days=KEEP_DAYS)).isoformat()
        kept = [days[d] for d in sorted(days) if d >= cutoff]
        if not kept:
            continue

        week_start = today - timedelta(days=today.weekday())
        data = {
            "region": region,
            "region_name": region_name,
            "group": group,
            "week_start": week_start.isoformat(),
            "updated_at": now.isoformat(timespec="seconds") if changed else old.get("updated_at"),
            "source_updated_at": (source_updated.astimezone(KYIV).isoformat(timespec="seconds")
                                  if source_updated else old.get("source_updated_at")),
            "days": kept,
        }
        if data != old:
            write_json(path, data)
        entries.append({
            "region": region,
            "region_name": region_name,
            "group": group,
            "file": rel,
            "updated_at": data["updated_at"],
        })
    return entries


async def run(out: Path) -> int:
    now = now_kyiv()
    old_index = read_json(out / "index.json") or {}
    old_entries = {(e["region"], e["group"]): e for e in old_index.get("groups", [])}
    entries: dict[tuple[str, str], dict] = {}
    ok = 0

    async with new_session() as session:
        for op_id, (region, region_name) in REGIONS.items():
            schedules = await fetch_operator(session, op_id, now)
            if schedules is None:
                # Source down: keep this region's previous entries so the files stay listed
                entries.update({k: v for k, v in old_entries.items() if k[0] == region})
                continue
            ok += 1
            fresh = export_region(out, region, region_name, schedules, now)
            entries.update({k: v for k, v in old_entries.items() if k[0] == region})
            entries.update({(e["region"], e["group"]): e for e in fresh})

    index = {
        "source": "https://github.com/fastiuk/ukraine-energy-monitor",
        "note": "Schedule data belongs to the distribution system operators",
        "timezone": "Europe/Kyiv",
        "slots": {"0": "світло є", "1": "немає всю годину",
                  "2": "немає перші 30 хв", "3": "немає другі 30 хв"},
        "groups": [entries[k] for k in sorted(entries)],
    }
    if index != old_index:
        write_json(out / "index.json", index)
    log.info("%d of %d regions fetched, %d groups listed", ok, len(REGIONS), len(entries))
    return 0 if ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--out", type=Path, default=Path("data"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(asyncio.run(run(args.out)))


if __name__ == "__main__":
    main()
