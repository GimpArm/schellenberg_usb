"""Direct function-level tests for runtime_translation_text.py.

Every other test file in this project calls these functions only
incidentally, as a side effect of whichever UI text happens to need
translating - this file is the one place that tests the module's own logic
directly: the English/key fallback chain in runtime_translation_text(),
translate_phrase()/yes_no()'s flat literal lookup, translate_block_reason()'s
own branching, and - most importantly for catching a future translation gap
before it ships - that every key present for one language is present for
all four, in both translation tables.

These are plain synchronous functions with no Home Assistant dependency
beyond reading hass.config.language, so a real `hass` fixture is not
needed - a minimal stand-in covers every call here, including hass=None.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from custom_components.schellenberg_usb.runtime_translation_text import (
    _PHRASE_TRANSLATIONS,
    _RUNTIME_TRANSLATION_TEXT,
    runtime_translation_text,
    translate_block_reason,
    translate_phrase,
    translate_position_detail,
    yes_no,
)


def _hass_with_language(language: str) -> Any:
    """A minimal stand-in for HomeAssistant - only .config.language is read."""
    return SimpleNamespace(config=SimpleNamespace(language=language))


# ---------------------------------------------------------------------------
# Translation-table integrity: every key present for one language must be
# present for all the others, in both tables. This is what actually
# enforces "every UI word gets a real translation in all 4 languages" going
# forward - a missing key would otherwise only surface as silent English
# fallback text in a language that is supposed to be fully translated.
# ---------------------------------------------------------------------------


def test_runtime_translation_text_keys_match_across_all_languages() -> None:
    english_keys = set(_RUNTIME_TRANSLATION_TEXT["en"])
    assert english_keys, "expected the English table not to be empty"
    for language in ("de", "es", "fr"):
        assert set(_RUNTIME_TRANSLATION_TEXT[language]) == english_keys, language


def test_phrase_translation_keys_match_across_all_languages() -> None:
    languages = list(_PHRASE_TRANSLATIONS)
    assert languages, "expected at least one translated language"
    reference_keys = set(_PHRASE_TRANSLATIONS[languages[0]])
    for language in languages[1:]:
        assert set(_PHRASE_TRANSLATIONS[language]) == reference_keys, language


# ---------------------------------------------------------------------------
# runtime_translation_text(): template lookup, parameter filling, and the
# English/key fallback chain for a missing language or key.
# ---------------------------------------------------------------------------


def test_runtime_translation_text_fills_in_a_german_template() -> None:
    hass = _hass_with_language("de")

    result = runtime_translation_text(hass, "device_fallback_name", device_id="ABCDEF")

    assert result == "Gerät ABCDEF"


def test_runtime_translation_text_fills_in_a_french_template() -> None:
    hass = _hass_with_language("fr")

    result = runtime_translation_text(
        hass, "cover_stop_failed", name="Salon", reason="x"
    )

    assert result == "Impossible d'arrêter Salon : x"


def test_runtime_translation_text_falls_back_to_english_for_an_unknown_language() -> (
    None
):
    hass = _hass_with_language("it")

    assert runtime_translation_text(hass, "none_word") == "None"


def test_runtime_translation_text_falls_back_to_the_key_itself_when_unknown() -> None:
    hass = _hass_with_language("de")

    assert runtime_translation_text(hass, "no_such_translation_key") == (
        "no_such_translation_key"
    )


def test_runtime_translation_text_defaults_to_english_with_no_hass() -> None:
    assert runtime_translation_text(None, "none_word") == "None"


# ---------------------------------------------------------------------------
# translate_phrase()/yes_no(): flat literal lookup for short, reusable
# English words, with English itself always passed straight through.
# ---------------------------------------------------------------------------


def test_translate_phrase_translates_a_known_literal_to_german() -> None:
    hass = _hass_with_language("de")

    assert translate_phrase(hass, "opening") == "öffnend"


def test_translate_phrase_leaves_english_unchanged() -> None:
    hass = _hass_with_language("en")

    assert translate_phrase(hass, "opening") == "opening"


def test_translate_phrase_falls_back_to_the_original_for_an_unknown_phrase() -> None:
    hass = _hass_with_language("de")

    assert translate_phrase(hass, "some future phrase") == "some future phrase"


def test_translate_phrase_translates_the_two_previously_missing_phrases() -> None:
    """Regression: "fresh calibration result" and "measured during pairing /
    not confirmed since restart" - cover.py's async_added_to_hass() sets
    both whenever a blind's startup position comes from a calibration that
    just completed - must exist in _PHRASE_TRANSLATIONS for de/es/fr, not
    just English. A gap here is invisible to
    test_phrase_translation_keys_match_across_all_languages above, which
    only checks the three non-English languages against each other: all
    three missing the same key stay mutually consistent with each other
    despite the gap, with translate_phrase()'s own silent fallback to the
    key itself mixing the plain English phrase into otherwise-translated
    text instead of raising.
    """
    for language in ("de", "es", "fr"):
        hass = _hass_with_language(language)
        for phrase in (
            "fresh calibration result",
            "measured during pairing / not confirmed since restart",
        ):
            translated = translate_phrase(hass, phrase)
            assert translated != phrase, (language, phrase)


def test_translate_phrase_translates_motor_report_and_unconfirmed_stop() -> None:
    """Regression: "motor report" and "unconfirmed stop" - two
    self._position_source_kind values cover.py already set before today's
    sl-frame motor-position feature, but neither was ever in
    _PHRASE_TRANSLATIONS for de/es/fr - a pre-existing gap the same as
    "fresh calibration result" above, just never previously caught since
    config_flow.py's Developer Tools page translates this same value via
    translate_phrase() too and silently fell back to the English literal.
    "motor report" in particular is now cover.py's own new
    extra_state_attributes property's single most common value once a
    motor starts confirming its own position, making this gap newly
    user-visible on the entity/dashboard itself rather than only in a
    diagnostics page a person has to go looking for.
    """
    for language in ("de", "es", "fr"):
        hass = _hass_with_language(language)
        for phrase in ("motor report", "unconfirmed stop"):
            translated = translate_phrase(hass, phrase)
            assert translated != phrase, (language, phrase)


def test_translate_phrase_translates_the_two_unconfirmed_timeout_phrases() -> None:
    """Regression: "unconfirmed - position update loop timed out" and
    "unconfirmed - backstop exhausted" - two more self._position_source_kind
    values cover.py already set before today's changes (cover.py's position
    update loop and its auto-stop backstop, respectively) - same
    pre-existing gap as "motor report"/"unconfirmed stop" above, found by
    a dedicated review of this same class of gap once cover.py's new
    extra_state_attributes property made position_source newly visible
    directly on the entity rather than only in diagnostics.
    """
    for language in ("de", "es", "fr"):
        hass = _hass_with_language(language)
        for phrase in (
            "unconfirmed - position update loop timed out",
            "unconfirmed - backstop exhausted",
        ):
            translated = translate_phrase(hass, phrase)
            assert translated != phrase, (language, phrase)


def test_translate_phrase_translates_the_secondary_activity_phrases() -> None:
    """Regression: cover.py's _handle_secondary_activity() sets three
    English phrases whenever a secondary status identity's own frame
    arrives and this blind's last confirmed direction is toggled as an
    unconfirmed guess - the short "secondary identity activity"
    (position_source_kind) and "unconfirmed - direction toggled" (status),
    plus the longer "secondary identity activity (direction toggled,
    unconfirmed)" (position_update_source, shown on its own "Details" row
    in config_flow.py's diagnostics - missed in an earlier pass of this
    same regression test, which checked only the two short phrases, since
    nothing else here reads position_update_source). All three must exist
    in _PHRASE_TRANSLATIONS for de/es/fr, not just English. Same gap
    test_phrase_translation_keys_match_across_all_languages above cannot
    catch on its own - see that function's own docstring for why.
    """
    for language in ("de", "es", "fr"):
        hass = _hass_with_language(language)
        for phrase in (
            "secondary identity activity",
            "secondary identity activity (direction toggled, unconfirmed)",
            "unconfirmed - direction toggled",
        ):
            translated = translate_phrase(hass, phrase)
            assert translated != phrase, (language, phrase)


def test_yes_no_translates_both_values_to_spanish() -> None:
    hass = _hass_with_language("es")

    assert yes_no(hass, True) == "Sí"
    assert yes_no(hass, False) == "No"


# ---------------------------------------------------------------------------
# translate_position_detail(): the "Details:" row of a position update.
# Unlike translate_phrase()'s flat lookup, cover.py's _handle_event() and
# _handle_secondary_activity() each splice a device_id/enum and/or the raw
# command byte into an otherwise-fixed English sentence, so no dictionary
# key can ever match the whole string - this recomposes it from the fixed
# words instead, leaving the interpolated values untouched.
# ---------------------------------------------------------------------------


def test_translate_position_detail_translates_the_primary_status_shape() -> None:
    """Regression: config_flow.py's copy-diagnostics "Details:" row showed
    this exact shape - "primary status 03DACC/0E command 00" - untranslated
    in German even with Home Assistant set to German, because
    translate_phrase()'s whole-string lookup can't match a value with a
    device_id/enum/command spliced into it. device_id, enum, and the raw
    command byte stay untouched either way - consistent with this same
    diagnostics text's own "Befehl"/"comando"/"commande" rows, which label
    the raw byte rather than translate it.
    """
    assert (
        translate_position_detail(
            _hass_with_language("de"), "primary status 03DACC/0E command 00"
        )
        == "Primärstatus 03DACC/0E Befehl 00"
    )
    assert (
        translate_position_detail(
            _hass_with_language("es"), "primary status 03DACC/0E command 00"
        )
        == "estado primario 03DACC/0E comando 00"
    )
    assert (
        translate_position_detail(
            _hass_with_language("fr"), "primary status 03DACC/0E command 00"
        )
        == "état principal 03DACC/0E commande 00"
    )


def test_translate_position_detail_translates_the_secondary_decoded_shape() -> None:
    """Mirrors the primary-status case above for
    _handle_secondary_activity()'s own "reliably decoded" shape - the
    branch taken once a secondary identity's frame decodes to a known
    move/stop value, not its toggle-guess fallback (which already uses the
    plain, already-translatable "secondary identity activity (direction
    toggled, unconfirmed)" phrase - see
    test_translate_phrase_translates_the_secondary_activity_phrases above).
    """
    detail = "secondary identity activity (reliably decoded) command 01"
    assert translate_position_detail(_hass_with_language("de"), detail) == (
        "Aktivität der sekundären Identität (zuverlässig dekodiert) Befehl 01"
    )
    assert translate_position_detail(_hass_with_language("es"), detail) == (
        "actividad de la identidad secundaria (decodificada de forma fiable) comando 01"
    )
    assert translate_position_detail(_hass_with_language("fr"), detail) == (
        "activité de l'identité secondaire (décodée de manière fiable) commande 01"
    )


def test_translate_position_detail_leaves_english_unchanged() -> None:
    hass = _hass_with_language("en")

    assert (
        translate_position_detail(hass, "primary status 03DACC/0E command 00")
        == "primary status 03DACC/0E command 00"
    )
    assert (
        translate_position_detail(
            hass, "secondary identity activity (reliably decoded) command 01"
        )
        == "secondary identity activity (reliably decoded) command 01"
    )


def test_translate_position_detail_falls_back_for_unmatched_values() -> None:
    """Every other, already-static position_update_source value (e.g.
    "Developer Tools manual position sync", or the secondary toggle-guess
    phrase) matches neither shape and must behave exactly like a plain
    translate_phrase() call did before this function existed - including
    passing an unrecognized future value through unchanged.
    """
    hass = _hass_with_language("de")

    assert translate_position_detail(
        hass, "Developer Tools manual position sync"
    ) == translate_phrase(hass, "Developer Tools manual position sync")
    assert translate_position_detail(
        hass, "secondary identity activity (direction toggled, unconfirmed)"
    ) == translate_phrase(
        hass, "secondary identity activity (direction toggled, unconfirmed)"
    )
    assert translate_position_detail(hass, "some future detail") == "some future detail"


# ---------------------------------------------------------------------------
# translate_block_reason(): api.py's stable transmit_block_reason codes,
# including the two codes that carry their own embedded value
# ("wrong_mode:<mode>", "pending_retry:<payload>").
# ---------------------------------------------------------------------------


def test_translate_block_reason_passes_none_through_unchanged() -> None:
    hass = _hass_with_language("de")

    assert translate_block_reason(hass, None) is None


def test_translate_block_reason_translates_a_plain_code() -> None:
    hass = _hass_with_language("de")

    assert (
        translate_block_reason(hass, "disconnected")
        == "der USB-Stick ist nicht verbunden"
    )


def test_translate_block_reason_translates_the_embedded_mode_for_wrong_mode() -> None:
    hass = _hass_with_language("de")

    result = translate_block_reason(hass, "wrong_mode:listening")

    assert result == (
        "der Stick ist im Modus Empfangsbereit, benötigt wird aber der "
        "Empfangsbereit-Modus"
    )


def test_translate_block_reason_keeps_the_raw_payload_for_pending_retry() -> None:
    """Unlike wrong_mode's embedded value, pending_retry's payload is a raw
    wire-format hex string, not a translatable phrase - it must come
    through unchanged inside the translated sentence.
    """
    hass = _hass_with_language("de")

    result = translate_block_reason(hass, "pending_retry:tr10910000")

    assert "tr10910000" in result  # type: ignore[operator]


def test_translate_block_reason_returns_an_unknown_code_unchanged() -> None:
    hass = _hass_with_language("de")

    assert translate_block_reason(hass, "some_future_code") == "some_future_code"
