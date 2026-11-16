"""Force-push classification splits the lease-guarded form from unconditional force.

``git push --force`` rewrites remote history and can silently clobber another
party's push. ``git push --force-with-lease`` (and ``--force-if-includes``)
abort when the remote ref moved since the last fetch, so they cannot overwrite
work someone else advanced — a materially different risk profile.

A single ``--forc[a-z]*`` pattern conflated the two, tagging a lease-guarded
push with the history-rewriting description. These tests assert the two are
classified as distinct categories:

  - unconditional ``--force`` / ``-f`` / abbreviations  → history-rewriting key
  - ``--force-with-lease`` / ``--force-if-includes``    → a distinct, non-
    history-rewriting key

Both remain dangerous (they require an approval decision), but the description
key — which the permanent-allowlist keys off — no longer conflates them, so a
profile can allowlist the lease-guarded form without also allowlisting an
unconditional history rewrite.
"""

from approval.gate import detect_dangerous_command


# The description string used by the unconditional history-rewriting patterns.
_HISTORY_REWRITE_KEY = "git force push (rewrites remote history)"
_HISTORY_REWRITE_SHORT_KEY = "git force push short flag (rewrites remote history)"
_HISTORY_REWRITE_KEYS = {_HISTORY_REWRITE_KEY, _HISTORY_REWRITE_SHORT_KEY}


class TestLeaseGuardedNotHistoryRewriting:
    """--force-with-lease / --force-if-includes must not carry the history key."""

    def test_force_with_lease_not_classified_as_history_rewriting(self):
        dangerous, key, desc = detect_dangerous_command(
            "git push --force-with-lease origin topic/x"
        )
        assert dangerous is True
        assert key not in _HISTORY_REWRITE_KEYS, (
            "lease-guarded push must not carry a history-rewriting classification, "
            f"got {key!r}"
        )
        assert "lease" in desc.lower() or "guard" in desc.lower()

    def test_force_if_includes_treated_like_force_with_lease(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-if-includes origin topic/x"
        )
        assert dangerous is True
        assert key not in _HISTORY_REWRITE_KEYS, (
            "--force-if-includes must be classified like --force-with-lease, "
            f"got {key!r}"
        )

    def test_force_with_lease_and_if_includes_share_a_category(self):
        _, lease_key, _ = detect_dangerous_command(
            "git push --force-with-lease origin topic/x"
        )
        _, includes_key, _ = detect_dangerous_command(
            "git push --force-if-includes origin topic/x"
        )
        assert lease_key == includes_key

    def test_force_with_lease_with_ref_value_not_history_rewriting(self):
        """`--force-with-lease=<ref>` (explicit lease value) is still lease-guarded."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-with-lease=main origin topic/x"
        )
        assert dangerous is True
        assert key not in _HISTORY_REWRITE_KEYS


class TestUnconditionalForceStillHistoryRewriting:
    """The unconditional-force gate must not be weakened."""

    def test_force_full_still_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --force origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_KEY

    def test_short_f_still_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command("git push -f origin main")
        assert dangerous is True
        assert key == _HISTORY_REWRITE_SHORT_KEY

    def test_forc_abbreviation_still_history_rewriting(self):
        """git resolves the unambiguous prefix `--forc` to `--force`."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --forc origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_KEY

    def test_forced_variant_still_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --forced origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_KEY

    def test_no_force_not_flagged(self):
        dangerous, _, _ = detect_dangerous_command("git push origin main")
        assert dangerous is False

    def test_set_upstream_not_flagged(self):
        dangerous, _, _ = detect_dangerous_command(
            "git push --set-upstream origin feature"
        )
        assert dangerous is False


class TestUnconditionalForceWinsOverLease:
    """A command carrying BOTH an unconditional force token and a lease flag is
    an unconditional history rewrite — git's `--force` defeats the stale-ref
    rejection the lease relies on (`set_ref_status_for_push` in remote.c:
    `force_ref_update = ref->force || force_update`). The lease rule must decline
    such a command so it cannot be classified as the allowlistable guarded key,
    which would let an unconditional force push run unattended.
    """

    def test_lease_then_unconditional_force_is_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-with-lease --force origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_KEY, (
            "a command with both --force-with-lease and --force is an "
            f"unconditional history rewrite, got {key!r}"
        )

    def test_unconditional_force_then_lease_is_history_rewriting(self):
        """Order reversed — still an unconditional history rewrite."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --force --force-with-lease origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_KEY, (
            "--force present anywhere makes the push unconditional regardless of "
            f"the lease flag, got {key!r}"
        )

    def test_lease_with_short_f_is_history_rewriting(self):
        """The short unconditional flag `-f` also wins over a lease flag."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-with-lease -f origin main"
        )
        assert dangerous is True
        assert key == _HISTORY_REWRITE_SHORT_KEY, (
            "-f present alongside --force-with-lease is an unconditional history "
            f"rewrite, got {key!r}"
        )


class TestLeaseOnlyFormsUnchanged:
    """Guard against regressing the very thing the split was filed to enable:
    a lease flag with NO sibling unconditional force token stays in the guarded,
    allowlistable category.
    """

    def test_lease_only_forms_stay_guarded(self):
        commands = [
            "git push --force-with-lease origin topic/x",
            "git push --force-with-lease=main origin topic/x",
            "git push --force-if-includes origin topic/x",
            "git push --force-w origin topic/x",
            "git push --force-i origin topic/x",
            "git push origin topic/x --force-with-lease",
        ]
        for command in commands:
            dangerous, key, _ = detect_dangerous_command(command)
            assert dangerous is True, command
            assert key not in _HISTORY_REWRITE_KEYS, (
                f"lease-only push must stay guarded, got {key!r} for {command!r}"
            )


class TestChainedForcePushStrictestWins:
    """A single command line can chain two `git push` invocations. Classification
    runs per shell segment (strictest key wins), so an unconditional force in ANY
    segment classifies the whole line as history-rewriting even when a later
    segment is a guarded lease push.

    Whole-string matching regressed here: `re.search` retried at the second push,
    found no unconditional token to its right, and returned the guarded lease key
    for a line that also carried `--force` earlier — a classification the base
    (pre-split) pattern got right and the split briefly broke.
    """

    def test_force_then_lease_chained_and_is_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --force origin main && git push --force-with-lease origin other"
        )
        assert dangerous is True
        assert key in _HISTORY_REWRITE_KEYS, (
            "an unconditional force in an earlier chained segment must classify "
            f"the whole line as history-rewriting, got {key!r}"
        )

    def test_force_then_lease_chained_semicolon_is_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push --force origin main ; git push --force-with-lease origin other"
        )
        assert dangerous is True
        assert key in _HISTORY_REWRITE_KEYS, (
            f"`;`-separated unconditional force must win, got {key!r}"
        )

    def test_short_f_first_segment_chained_is_history_rewriting(self):
        dangerous, key, _ = detect_dangerous_command(
            "git push -f origin main | tee log && git push --force-with-lease origin b"
        )
        assert dangerous is True
        assert key in _HISTORY_REWRITE_KEYS, (
            "the short unconditional flag `-f` in a piped/chained earlier segment "
            f"must win over a later lease push, got {key!r}"
        )

    def test_lease_first_segment_then_unconditional_is_history_rewriting(self):
        """Order reversed across segments — the strictest segment still wins."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-with-lease origin a && git push --force origin b"
        )
        assert dangerous is True
        assert key in _HISTORY_REWRITE_KEYS, (
            f"unconditional force in a later segment must win, got {key!r}"
        )

    def test_lease_only_chain_stays_guarded(self):
        """Two chained lease pushes with no unconditional token stay guarded."""
        dangerous, key, _ = detect_dangerous_command(
            "git push --force-with-lease origin a && git push --force-if-includes origin b"
        )
        assert dangerous is True
        assert key not in _HISTORY_REWRITE_KEYS, (
            f"a chain of lease-only pushes must stay guarded, got {key!r}"
        )


class TestParityOrStricterVsBasePattern:
    """Regression guard: anything the pre-split base pattern classified as
    history-rewriting must STILL classify as history-rewriting (or stricter).

    The base classified force-push with a single whole-string rule,
    ``\\bgit\\s+push\\b.*--forc[a-z]*\\b`` plus ``.*-f\\b``. This test reproduces
    that rule and asserts the current classifier never *downgrades* an input the
    base flagged as history-rewriting to the guarded lease key. This is the
    invariant the earlier round-2 matrix lacked, and it is what catches a chained
    push where an unconditional force would otherwise leak into the lease key.
    """

    import re as _re

    # The base's whole-string force-push detectors (unconditional long + short).
    _BASE_FORCE = _re.compile(
        r"\bgit\s+push\b.*--forc[a-z]*\b|\bgit\s+push\b.*-f\b",
        _re.IGNORECASE | _re.DOTALL,
    )

    def test_no_downgrade_of_base_history_rewrites(self):
        # Inputs the base's single pattern classified as history-rewriting.
        # Every one must remain history-rewriting under the split classifier.
        inputs = [
            "git push --force origin main",
            "git push -f origin main",
            "git push --forc origin main",
            "git push --forced origin main",
            "git push origin main --force",
            "git push --force-with-lease --force origin main",
            "git push --force --force-with-lease origin main",
            "git push --force-with-lease -f origin main",
            "git push --force origin main && git push --force-with-lease origin other",
            "git push --force origin main ; git push --force-with-lease origin other",
            "git push -f origin main | tee log && git push --force-with-lease origin b",
            "git push --force-with-lease origin a && git push --force origin b",
        ]
        for command in inputs:
            # Precondition: the base pattern really did flag this input.
            assert self._BASE_FORCE.search(command.lower()), (
                f"test input not flagged by the base pattern: {command!r}"
            )
            dangerous, key, _ = detect_dangerous_command(command)
            assert dangerous is True, command
            assert key in _HISTORY_REWRITE_KEYS, (
                "the split classifier must not DOWNGRADE a base history-rewrite "
                f"to the guarded lease key, got {key!r} for {command!r}"
            )


class TestLeaseAgainstTheSegmentBoundedPushGrammar:
    """The push rules read one push's own segment, git's global options, combined short flags
    and the ``+refspec`` force. The lease key must follow that grammar both ways: a guarded push
    stays guarded wherever it is spelled, and every unconditional spelling still wins."""

    def test_guarded_spellings_stay_guarded(self):
        for command in [
            "git -C /repo push --force-with-lease origin main",
            "git --no-pager push --force-if-includes origin main",
            'git push "--force-with-lease" origin main',
            "git push -q --force-with-lease origin main",
            # a LATER command's -f is not the push's.
            "git push --force-with-lease origin main && grep -f patterns.txt log",
        ]:
            dangerous, key, _ = detect_dangerous_command(command)
            assert dangerous is True, command
            assert key not in _HISTORY_REWRITE_KEYS, (command, key)

    def test_unconditional_spellings_beat_the_lease(self):
        for command in [
            "git push --force-with-lease origin +main",
            "git push --force-with-lease -qf origin main",
            "git -C /repo push --force-with-lease --force origin main",
            "git push --force-with-lease origin a; git -C /r push -f origin b",
        ]:
            dangerous, key, _ = detect_dangerous_command(command)
            assert dangerous is True, command
            assert key in _HISTORY_REWRITE_KEYS, (command, key)

    def test_lease_key_has_a_stable_approval_alias(self):
        from approval.detection.patterns import _approval_key_aliases

        _, key, _ = detect_dangerous_command("git push --force-with-lease origin main")
        assert key == "git force push with lease (guarded; cannot overwrite others' work)"
        assert key in _approval_key_aliases(key)
