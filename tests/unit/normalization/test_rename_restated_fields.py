from gotham.interface.scripts.normalization.rename_restated_fields import renamed


def test_renames_fields_and_enum_values_but_keeps_free_text():
    doc = {
        "is_restated": True,
        "restated_info": {
            "restatement_type": "derived_from_restated",
            "revision_type": "FORMAL_REVISION",
            "evidence_text": "restated consolidated financial statements",
        },
        "revisions": [{"role": "comparative_restatement"}],
    }

    new = renamed(doc)

    assert new == {
        "is_revised": True,
        "revised_info": {
            "revision_source": "derived_from_revised",
            "revision_type": "FORMAL_RESTATEMENT",
            "evidence_text": "restated consolidated financial statements",
        },
        "revisions": [{"role": "comparative_revision"}],
    }
    assert renamed(new) == new
