"""Regression tests for xAI provider label disambiguation."""

from hermes_cli.providers import get_label


def test_xai_oauth_provider_label_is_not_collapsed_to_api_key_label():
    """The model picker must distinguish xAI API-key and OAuth providers."""
    oauth = get_label("xai-oauth")
    assert oauth != get_label("xai")
    assert "OAuth" in oauth
    assert get_label("grok-oauth") == oauth
