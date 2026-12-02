"""Non-destructive selection of public three-day overview data and checkpoints.

A checkpoint is working progress, not a replacement for an already complete
published snapshot. The only permissible merge from a partial checkpoint is
filling genuinely absent records; an existing valid published metric wins.
"""
from copy import deepcopy
from datetime import date, timedelta
import math

MODELS = ('ECMWF IFS 0.25°', 'GFS Global')
DIRECTIONS = ('morning', 'evening')


def _finite_number(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(float(value)))


def _numeric_or_explicitly_unresolved(row, field, status_field):
    value = row.get(field)
    if _finite_number(value):
        return True
    return value is None and row.get(status_field) == 'unresolved'


def valid_record(row):
    """A usable record may contain explicitly unresolved secondary metrics.

    Probability must always be numeric. Legacy rows need numeric color and
    geometry; new rows may leave either metric unknown only when its explicit
    status is ``unresolved``. An absent value without its status is rejected.
    """
    if not isinstance(row, dict) or not _finite_number(row.get('probability')):
        return False
    if not _numeric_or_explicitly_unresolved(row, 'color_score', 'color_score_status'):
        return False
    if not _numeric_or_explicitly_unresolved(row, 'burn_scale', 'burn_scale_status'):
        return False
    # A probability-only result is still publishable when every missing
    # secondary metric is explicitly marked unresolved. It must never be
    # confused with a complete forecast or silently converted to zero.
    return True


def publishable_record(row):
    """Validate a new updater record, including explicit visual-scale status."""
    return (valid_record(row) and
            _numeric_or_explicitly_unresolved(
                row, 'visual_burn_scale', 'visual_burn_scale_status'))


def record_is_partial(row):
    if not isinstance(row, dict):
        return False
    if row.get('record_status') == 'partial':
        return True
    return any(row.get(field) is None and row.get(status_field) == 'unresolved'
               for field, status_field in (
                   ('color_score', 'color_score_status'),
                   ('burn_scale', 'burn_scale_status'),
                   ('visual_burn_scale', 'visual_burn_scale_status'))) or (
                       'visual_burn_scale' in row and row.get('visual_burn_scale') is None)


def record_quality(row):
    """Number of independently computed forecast metrics in a usable row."""
    if not isinstance(row, dict):
        return 0
    return sum(_finite_number(row.get(field)) for field in
               ('probability', 'color_score', 'burn_scale', 'visual_burn_scale'))


def count_valid(snapshot, dates, models=MODELS):
    days = (snapshot or {}).get('days') if isinstance(snapshot, dict) else None
    if not isinstance(days, list):
        return 0
    index = {str(day.get('date')): day for day in days if isinstance(day, dict)}
    return sum(valid_record(((index.get(day) or {}).get(direction) or {}).get(model))
               for day in dates for direction in DIRECTIONS for model in models)


def expected_dates(first_day, count=3):
    first = date.fromisoformat(str(first_day))
    return [(first + timedelta(days=i)).isoformat() for i in range(count)]


def restore_missing_only(published, checkpoint, dates, completed, city, models=MODELS):
    """Return (snapshot, filled_count) without overwriting published rows.

    The checkpoint is only trusted for explicitly completed task identifiers.
    It is never promoted as an entire new snapshot, and its stale inherited
    records cannot overwrite a published result.
    """
    if not isinstance(published, dict) or not isinstance(checkpoint, dict):
        return published, 0
    result = deepcopy(published)
    dst_days = result.get('days')
    source_days = checkpoint.get('days')
    if not isinstance(dst_days, list) or not isinstance(source_days, list):
        return published, 0
    valid_dates = set(dates)
    by_src = {str(day.get('date')): day for day in source_days if isinstance(day, dict)}
    by_dst = {str(day.get('date')): day for day in dst_days if isinstance(day, dict)}
    completed = set(completed or ())
    filled = 0
    for day_str in dates:
        src = by_src.get(day_str)
        if not isinstance(src, dict):
            continue
        dst = by_dst.get(day_str)
        if dst is None:
            dst = {'date': day_str, 'morning': {}, 'evening': {}}
            dst_days.append(dst)
            by_dst[day_str] = dst
        for direction in DIRECTIONS:
            src_group = src.get(direction) or {}
            if not isinstance(src_group, dict):
                continue
            dst_group = dst.setdefault(direction, {})
            if not isinstance(dst_group, dict):
                continue
            for model in models:
                task_id = '|'.join((city, day_str, model, direction))
                src_record = src_group.get(model)
                dst_record=dst_group.get(model)
                if task_id in completed and valid_record(src_record):
                    if (not valid_record(dst_record) or
                            record_quality(src_record) > record_quality(dst_record)):
                        dst_group[model] = deepcopy(src_record)
                        filled += 1
                    elif isinstance(dst_record,dict) and isinstance(src_record,dict):
                        old_visual=dst_record.get('visual_burn_scale')
                        new_visual=src_record.get('visual_burn_scale')
                        if (not isinstance(old_visual,(int,float)) or isinstance(old_visual,bool)) and isinstance(new_visual,(int,float)) and not isinstance(new_visual,bool):
                            dst_record['visual_burn_scale']=new_visual
                            if src_record.get('visual_burn_scale_label') is not None:
                                dst_record['visual_burn_scale_label']=src_record.get('visual_burn_scale_label')
                            filled += 1
    dst_days.sort(key=lambda d: str(d.get('date', '')))
    # Keep the official publication timestamp. A checkpoint cannot assert
    # that the full 12-item batch was published at its saved_at time.
    return result, filled
