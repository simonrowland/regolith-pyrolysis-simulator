import simulator.battery.score as score_module


KRESS91_WORK_IDS = (
    "10.1007/bf00307328",
    "17c2de399c5e8a040b2950af856c12e4c625b79f8c976a8812acf98a5704a9ae",
    "10.2475/ajs.246.9.529",
    "10.1007/bf00373086",
)


def test_kress91_fit_work_ids_expand_only_with_registration(monkeypatch):
    alias = score_module._KRESS91_SOURCES[0]
    assert score_module.expand_coefficient_sources((alias,)) == KRESS91_WORK_IDS

    monkeypatch.delitem(score_module.COEFFICIENT_SOURCE_STORE_IDS, alias)
    assert score_module.expand_coefficient_sources((alias,)) == (alias,)
