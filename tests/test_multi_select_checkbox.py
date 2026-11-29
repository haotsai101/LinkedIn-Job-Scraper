from linkedin_apply import _is_multi_select, _multi_option_indices


def test_detects_select_all_group():
    assert _is_multi_select({"kind": "checkbox-group", "label": "Select all that are relevant"})
    assert not _is_multi_select({"kind": "checkbox-group", "label": "How did you hear about us?"})
    assert not _is_multi_select({"kind": "radio", "label": "Select all that apply"})


def test_indices_match_listed_options_only():
    opts = ["Python", "Ruby", "Java", "C/C++"]
    assert _multi_option_indices("python, Java ,Cobol", opts) == [0, 2]
    assert _multi_option_indices("", opts) == []


def test_us_citizen_question_is_not_answered_yes():
    from linkedin_apply import _get_profile_value
    p = {"work_authorization": "OPT"}
    q = "Are you a U.S. citizen and authorized to work in the United States?"
    assert _get_profile_value(p, q, "radio") == "No"
    q = "Are you a US citizen or authorized to work in the US?"
    assert _get_profile_value(p, q, "radio") == "Yes"
    q = "Are you legally authorized to work in the United States?"
    assert _get_profile_value(p, q, "radio") == "Yes"
