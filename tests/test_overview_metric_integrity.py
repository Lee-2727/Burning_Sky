from engine import _confirmed_low_mid_high_zero
from burning_sky.overview_snapshot_guard import publishable_record, valid_record, record_is_partial


def test_no_range_or_incomplete_mid_high_data_is_not_zero_cloud():
    assert not _confirmed_low_mid_high_zero(0.0, 0.0, 0.0)
    assert not _confirmed_low_mid_high_zero(100.0, 70.0, 0.0)
    assert not _confirmed_low_mid_high_zero(100.0, 100.0, 5.0)


def test_complete_sampled_mid_high_resource_below_five_percent_can_be_zero():
    assert _confirmed_low_mid_high_zero(100.0, 100.0, 4.9)


def test_partial_record_is_publishable_without_filling_unknown_with_zero():
    row = {
        'probability': 56.0,
        'color_score': None,
        'color_score_status': 'unresolved',
        'burn_scale': 0.0,
        'burn_scale_status': 'scored',
        'visual_burn_scale': 0.0,
        'visual_burn_scale_status': 'scored',
        'record_status': 'partial',
    }
    assert valid_record(row)
    assert publishable_record(row)
    assert record_is_partial(row)
    assert row['color_score'] is None


def test_probability_only_result_is_publishable_only_with_explicit_unknown_statuses():
    row = {
        'probability': 12.0,
        'color_score': None, 'color_score_status': 'unresolved',
        'burn_scale': None, 'burn_scale_status': 'unresolved',
        'visual_burn_scale': None, 'visual_burn_scale_status': 'unresolved',
        'record_status': 'partial',
    }
    assert valid_record(row)
    assert publishable_record(row)
    assert record_is_partial(row)
    legacy_unmarked = {'probability': 12.0}
    assert not valid_record(legacy_unmarked)