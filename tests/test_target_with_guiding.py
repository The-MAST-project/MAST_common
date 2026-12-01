from common.models.targets import Target


def test_with_guiding_defaults_to_true_like_the_acquisition_handover():
    assert Target(ra_hours="5", dec_degrees="10").with_guiding is True


def test_with_guiding_can_be_switched_off():
    assert Target(ra_hours="5", dec_degrees="10", with_guiding=False).with_guiding is False


def test_with_guiding_follows_dec_and_has_its_tooltip():
    props = Target.model_json_schema()["properties"]
    names = list(props)
    assert names.index("with_guiding") == names.index("dec_degrees") + 1
    assert props["with_guiding"]["ui"]["tooltip"] == "Start guiding after the acquisition"
    assert props["with_guiding"]["ui"]["widget"] == "checkbox"
