"""Static contract, syntax, security, and packaging tests for wc-codi-pey-gateway."""

from __future__ import annotations

import re
import subprocess
import zipfile
from pathlib import Path

import pytest

from lambdas import codi_core

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = REPO_ROOT / "wordpress-plugin" / "wc-codi-pey-gateway"
PACKAGE_SCRIPT = REPO_ROOT / "scripts" / "package_plugin.sh"
DIST_ZIP = REPO_ROOT / "dist" / "wc-codi-pey-gateway.zip"

PHP_FILES = [
    PLUGIN_DIR / "wc-codi-pey-gateway.php",
    PLUGIN_DIR / "includes" / "class-wc-codi-gateway.php",
    PLUGIN_DIR / "includes" / "class-wc-codi-blocks.php",
    PLUGIN_DIR / "includes" / "class-wc-codi-rest.php",
]

JS_FILES = [
    PLUGIN_DIR / "assets" / "js" / "codi-blocks.js",
    PLUGIN_DIR / "assets" / "js" / "codi-checkout-poll.js",
]

REQUIRED_FILES = [
    *PHP_FILES,
    *JS_FILES,
    PLUGIN_DIR / "assets" / "css" / "codi-gateway.css",
    PLUGIN_DIR / "LICENSE",
    PACKAGE_SCRIPT,
    REPO_ROOT / "README.md",
]

EXPECTED_META_KEYS = (
    "_codi_charge_id",
    "_codi_mode",
    "_codi_num_ref",
    "_codi_expires_at",
    "_codi_qr_image",
    "_codi_qr_string",
    "_codi_id",
    "_codi_phone_masked",
    "_codi_transaction_id",
    "_codi_needs_review",
    "_codi_review_reason",
)


def _check_php_balanced_delimiters(source: str, path: Path) -> None:
    """Verify balanced (), [], {} inside PHP mode (ignoring HTML blocks, strings, comments)."""
    pairs = {"(": ")", "[": "]", "{": "}"}
    closing = {")": "(", "]": "[", "}": "{"}
    stack: list[tuple[str, int]] = []

    i = 0
    n = len(source)
    line = 1
    in_php = False
    state = "NORMAL"  # NORMAL, SQ, DQ, LINE_COMMENT, BLOCK_COMMENT

    while i < n:
        ch = source[i]
        if ch == "\n":
            line += 1

        if not in_php:
            if source.startswith("<?php", i):
                in_php = True
                i += 5
                continue
            i += 1
            continue

        if state == "LINE_COMMENT":
            if ch == "\n":
                state = "NORMAL"
            i += 1
            continue

        if state == "BLOCK_COMMENT":
            if source.startswith("*/", i):
                state = "NORMAL"
                i += 2
                continue
            i += 1
            continue

        if state == "SQ":
            if ch == "\\" and i + 1 < n:
                if source[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == "'":
                state = "NORMAL"
            i += 1
            continue

        if state == "DQ":
            if ch == "\\" and i + 1 < n:
                if source[i + 1] == "\n":
                    line += 1
                i += 2
                continue
            if ch == '"':
                state = "NORMAL"
            i += 1
            continue

        # NORMAL PHP mode
        if source.startswith("?>", i):
            in_php = False
            i += 2
            continue
        if source.startswith("//", i):
            state = "LINE_COMMENT"
            i += 2
            continue
        if ch == "#":
            state = "LINE_COMMENT"
            i += 1
            continue
        if source.startswith("/*", i):
            state = "BLOCK_COMMENT"
            i += 2
            continue
        if ch == "'":
            state = "SQ"
            i += 1
            continue
        if ch == '"':
            state = "DQ"
            i += 1
            continue

        if ch in pairs:
            stack.append((ch, line))
        elif ch in closing:
            assert stack, f"{path}: unmatched closing '{ch}' at line {line}"
            open_ch, open_line = stack.pop()
            assert pairs[open_ch] == ch, (
                f"{path}: mismatched '{open_ch}' (line {open_line}) with '{ch}' (line {line})"
            )

        i += 1

    assert state in ("NORMAL", "LINE_COMMENT"), f"{path}: unterminated state {state}"
    assert not stack, f"{path}: unclosed delimiters remaining: {stack}"


def test_required_plugin_files_and_licenses_exist() -> None:
    for path in REQUIRED_FILES:
        assert path.is_file(), f"Missing deliverable file: {path}"

    plugin_license = (PLUGIN_DIR / "LICENSE").read_text(encoding="utf-8")
    assert "GNU GENERAL PUBLIC LICENSE" in plugin_license
    assert "Version 2, June 1991" in plugin_license

    root_license = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in root_license

    bootstrap = PHP_FILES[0].read_text(encoding="utf-8")
    assert "License: GPL-2.0-or-later" in bootstrap

    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "```mermaid" in readme
    assert "AWS_REGION" in readme
    assert "MIT" in readme
    assert "GPLv2-or-later" in readme


def test_zero_upstream_brand_or_ip_leakage_across_repo() -> None:
    ignored_dirs = {".git", ".venv", "cdk.out", "dist", "lambda_build", "__pycache__", ".pytest_cache", "node_modules"}
    brand_a = "".join(("a", "g", "e", "s"))
    brand_b_part1 = "".join(("peque", "[n\u00f1]", "os"))
    brand_b_part2 = "".join(("inven", "tores"))
    forbidden_patterns = (
        re.compile(rf"\b{brand_a}\b", re.IGNORECASE),
        re.compile(rf"_{brand_a}_", re.IGNORECASE),
        re.compile(rf"{brand_b_part1}\s+{brand_b_part2}", re.IGNORECASE),
        re.compile(rf"\b{brand_b_part2}\b", re.IGNORECASE),
    )

    for path in REPO_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part in ignored_dirs for part in path.parts):
            continue
        if path.suffix in {".pyc", ".png", ".zip"}:
            continue
        content = path.read_text(encoding="utf-8", errors="ignore")
        for pattern in forbidden_patterns:
            match = pattern.search(content)
            assert match is None, f"Forbidden brand reference {match.group(0)!r} found in {path}"


def test_php_files_have_balanced_syntax_guards_and_no_legacy_meta() -> None:
    all_php = ""
    for php_path in PHP_FILES:
        src = php_path.read_text(encoding="utf-8")
        assert src.startswith("<?php\n"), f"{php_path} must start cleanly with <?php"
        assert "defined( 'ABSPATH' )" in src, f"{php_path} missing ABSPATH guard"
        _check_php_balanced_delimiters(src, php_path)
        assert "wp_remote_response_code" not in src, f"{php_path} uses nonexistent wp_remote_response_code()"
        assert "get_post_meta(" not in src and "update_post_meta(" not in src, (
            f"{php_path} must use HPOS-safe $order->get_meta() / update_meta_data()"
        )
        all_php += "\n" + src

    # HPOS and Blocks compatibility declarations
    bootstrap = PHP_FILES[0].read_text(encoding="utf-8")
    assert re.search(
        r"FeaturesUtil::declare_compatibility\(\s*'custom_order_tables'\s*,\s*__FILE__\s*,\s*true\s*\)",
        bootstrap,
    )
    assert re.search(
        r"FeaturesUtil::declare_compatibility\(\s*'cart_checkout_blocks'\s*,\s*__FILE__\s*,\s*true\s*\)",
        bootstrap,
    )

    # No Pey secrets stored or sent from WordPress
    for forbidden_wp in ("'pey_api_key'", "'pey_webhook_secret'", "Authorization' => 'Bearer"):
        assert forbidden_wp not in all_php

    # Naming compliance & default gateway title
    assert "Pago con CoDi (QR o Notificación Push)" in all_php


def test_woocommerce_meta_hooks_rest_and_hmac_contract() -> None:
    gateway_php = (PLUGIN_DIR / "includes" / "class-wc-codi-gateway.php").read_text(encoding="utf-8")
    rest_php = (PLUGIN_DIR / "includes" / "class-wc-codi-rest.php").read_text(encoding="utf-8")
    blocks_php = (PLUGIN_DIR / "includes" / "class-wc-codi-blocks.php").read_text(encoding="utf-8")
    combined_php = gateway_php + "\n" + rest_php

    for meta_key in EXPECTED_META_KEYS:
        assert meta_key in combined_php, f"Missing expected HPOS meta key {meta_key}"

    # Exact domain hooks consumed by downstream plugins
    assert "do_action( 'codi_gw_payment_confirmed', $order, $payload )" in rest_php
    assert "do_action( 'codi_gw_payment_review_required', $order, $payload )" in rest_php
    assert "apply_filters( 'codi_gw_order_status_response', $response, $order )" in rest_php

    # Exact REST routes, fallback, bounded locking, and no-store cache headers
    assert "'codi-gw/v1'" in rest_php
    assert "'/callback'" in rest_php
    assert "'/order-status/(?P<order_id>\\d+)'" in rest_php
    assert "wp_remote_get(" in rest_php
    assert "'/charges/'" in rest_php
    assert "LOCK_TTL_SECONDS" in rest_php
    assert "LOCK_MAX_WAIT_USEC" in rest_php
    assert "return 'locked_busy';" in rest_php
    assert re.search(
        r"if\s*\(\s*!\s*\$acquired\s*\)\s*\{\s*return\s*'locked_busy'\s*;\s*\}",
        rest_php,
    ), "apply_payment_event_locked() must return 'locked_busy' early when lock is not acquired"
    assert rest_php.index("return 'locked_busy';") < rest_php.index("self::apply_payment_event( $order, $payload )")
    assert "503" in rest_php
    assert "no-store, no-cache, must-revalidate, max-age=0" in rest_php
    assert "Pragma', 'no-cache'" in rest_php

    # Charge creation request contract & sanitization/escaping primitives
    assert "wp_remote_post(" in gateway_php
    assert "'/charges'" in gateway_php
    assert "'callbackUrl'" in gateway_php
    assert "'siteUrl'" in gateway_php
    assert "'X-Gateway-Token'" in combined_php
    for helper_name in ("esc_html", "esc_attr", "esc_url", "sanitize_text_field", "absint", "update_meta_data", "get_meta"):
        assert helper_name in combined_php, f"Missing expected sanitization/HPOS helper {helper_name}"

    # Exact HMAC verification matching codi_core.sign_callback_payload
    assert "X-Codi-Timestamp" in rest_php
    assert "X-Codi-Signature" in rest_php
    assert "MAX_TIMESTAMP_DRIFT = 300" in rest_php
    assert "hash_hmac( 'sha256', $timestamp . '.' . $raw_body, $secret )" in rest_php
    assert "'sha256=' ." in rest_php
    assert "hash_equals(" in rest_php
    sample_sig = codi_core.sign_callback_payload('{"event":"PAID"}', 1765574400, "secret")
    assert sample_sig.startswith("sha256=") and len(sample_sig) == 7 + 64

    # Exact state transitions
    assert "payment_complete(" in rest_php
    assert "PAID_ON_CANCELLED_ORDER" in rest_php
    assert "DUPLICATE_PAYMENT_ON_QR" in rest_php
    assert "update_status( 'on-hold'" in rest_php

    # Exact qrImage raw base64 prefix check & safe rendering (not esc_url on data:image/)
    assert "strpos( $qr, 'data:image/' )" in gateway_php
    assert "'data:image/png;base64,' . $clean_base64" in gateway_php
    assert "esc_url( $qr_image )" not in gateway_php
    assert "esc_attr( $qr_image )" in gateway_php

    # Blocks PHP support
    assert "AbstractPaymentMethodType" in blocks_php
    assert "codi-blocks.js" in blocks_php


def test_js_files_pass_node_syntax_check_and_blocks_contract() -> None:
    for js_path in JS_FILES:
        proc = subprocess.run(
            ["node", "--check", str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"node --check failed for {js_path}: {proc.stderr}"

    blocks_js = (PLUGIN_DIR / "assets" / "js" / "codi-blocks.js").read_text(encoding="utf-8")
    assert "window.wp.element.createElement" in blocks_js
    assert "window.wc.wcBlocksRegistry.registerPaymentMethod" in blocks_js
    assert "paymentMethodData" in blocks_js
    assert "codi_mode" in blocks_js
    assert "codi_phone" in blocks_js

    poll_js = (PLUGIN_DIR / "assets" / "js" / "codi-checkout-poll.js").read_text(encoding="utf-8")
    assert "codiGwPaymentConfirmed" in poll_js
    assert "data-poll-url" in poll_js
    assert "cache: 'no-store'" in poll_js


def test_package_plugin_script_builds_valid_wordpress_zip() -> None:
    proc = subprocess.run(
        ["bash", str(PACKAGE_SCRIPT)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"package_plugin.sh failed: {proc.stderr}"
    assert DIST_ZIP.is_file(), f"Expected packaged archive at {DIST_ZIP}"

    with zipfile.ZipFile(DIST_ZIP, "r") as zf:
        names = set(zf.namelist())
        assert "wc-codi-pey-gateway/wc-codi-pey-gateway.php" in names
        assert "wc-codi-pey-gateway/LICENSE" in names
        assert "wc-codi-pey-gateway/includes/class-wc-codi-gateway.php" in names
        assert "wc-codi-pey-gateway/includes/class-wc-codi-blocks.php" in names
        assert "wc-codi-pey-gateway/includes/class-wc-codi-rest.php" in names
        assert "wc-codi-pey-gateway/assets/js/codi-blocks.js" in names
        assert "wc-codi-pey-gateway/assets/js/codi-checkout-poll.js" in names
        assert "wc-codi-pey-gateway/assets/css/codi-gateway.css" in names

        for entry in names:
            assert entry.startswith("wc-codi-pey-gateway/"), f"Unexpected top-level entry: {entry}"
            assert ".DS_Store" not in entry
            assert "__pycache__" not in entry
            assert not entry.endswith(".pyc")
