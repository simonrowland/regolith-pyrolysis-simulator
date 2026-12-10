import json

from tests.test_high_t_melt_activity import (
    BASE_MELT_MOL,
    _physics_metadata_payload,
    _provider,
    _request,
)


def _dump(tag, result):
    meta = _physics_metadata_payload(result, exclude_b813_temperature_notices=True)
    print("META-" + tag + " " + json.dumps(meta, sort_keys=True, default=repr))


def test_zz_hight_meta():
    _dump("openimcc2400", _provider().dispatch(_request(BASE_MELT_MOL, 2400.65)))
    _dump(
        "cg1800",
        _provider().dispatch(
            _request(BASE_MELT_MOL, 1800.0, high_t_melt_activity="constant_gamma")
        ),
    )
    assert False, "probe: always fail so the captured output is printed"
