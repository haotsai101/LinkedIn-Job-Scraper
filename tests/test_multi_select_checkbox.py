from linkedin_apply import _is_multi_select, _multi_option_indices


def test_detects_select_all_group():
    assert _is_multi_select({"kind": "checkbox-group", "label": "Select all that are relevant"})
    assert not _is_multi_select({"kind": "checkbox-group", "label": "How did you hear about us?"})
    assert not _is_multi_select({"kind": "radio", "label": "Select all that apply"})


def test_indices_match_listed_options_only():
    opts = ["Python", "Ruby", "Java", "C/C++"]
    assert _multi_option_indices("python, Java ,Cobol", opts) == [0, 2]
    assert _multi_option_indices("", opts) == []
