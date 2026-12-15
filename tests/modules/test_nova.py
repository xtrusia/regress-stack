# Copyright 2025 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

import json
import re
import subprocess

import pytest


from regress_stack.modules import nova


def test_nova_packages_include_qemu_spice_support():
    assert "qemu-system-modules-spice" in nova.determine_packages()


def test_compute_settings_force_config_drive_on_arm64(monkeypatch):
    monkeypatch.setattr(nova, "virt_type", lambda: "kvm")
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "arm64")
    assert nova._compute_settings() == [
        ("libvirt", "virt_type", "kvm"),
        ("DEFAULT", "force_config_drive", "true"),
        ("workarounds", "skip_cpu_compare_on_dest", "true"),
    ]


def test_compute_settings_on_amd64(monkeypatch):
    monkeypatch.setattr(nova, "virt_type", lambda: "kvm")
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "amd64")
    assert nova._compute_settings() == [("libvirt", "virt_type", "kvm")]


def test_configure_tempest_excludes_reboot_tests_on_arm64(tmp_path, monkeypatch):
    monkeypatch.setattr(nova, "TEST_EXCLUDE_REGEXES", [])
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "arm64")
    nova.configure_tempest(tmp_path / "tempest.conf")
    nova.configure_tempest(tmp_path / "tempest.conf")
    assert nova.TEST_EXCLUDE_REGEXES == nova.ARM64_EXCLUDE_REGEXES


def test_configure_tempest_selects_migrations_with_two_computes(tmp_path, monkeypatch):
    settings = []
    monkeypatch.setattr(nova, "TEST_INCLUDE_REGEXES", [])
    monkeypatch.setattr(nova, "TEST_EXCLUDE_REGEXES", [])
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "amd64")
    monkeypatch.setattr(nova.topology, "migrations_available", lambda: True)
    monkeypatch.setattr(nova, "_tempest_has_metadata_meter", lambda: False)
    monkeypatch.setattr(
        nova.module_utils, "cfg_set", lambda path, *args: settings.extend(args)
    )
    nova.configure_tempest(tmp_path / "tempest.conf")
    nova.configure_tempest(tmp_path / "tempest.conf")
    assert nova.TEST_INCLUDE_REGEXES == nova.MIGRATION_INCLUDE_REGEXES
    assert nova.TEST_EXCLUDE_REGEXES == []
    assert ("compute-feature-enabled", "live_migration", "true") in settings
    assert ("compute-feature-enabled", "cold_migration", "true") in settings


def test_configure_tempest_excludes_live_migration_with_metadata_meter(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(nova, "TEST_INCLUDE_REGEXES", [])
    monkeypatch.setattr(nova, "TEST_EXCLUDE_REGEXES", [])
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "amd64")
    monkeypatch.setattr(nova.topology, "migrations_available", lambda: True)
    monkeypatch.setattr(nova, "_tempest_has_metadata_meter", lambda: True)
    monkeypatch.setattr(nova.module_utils, "cfg_set", lambda *args: None)
    nova.configure_tempest(tmp_path / "tempest.conf")
    nova.configure_tempest(tmp_path / "tempest.conf")
    assert nova.TEST_EXCLUDE_REGEXES == nova.METADATA_METER_EXCLUDE_REGEXES
    name = (
        "tempest.scenario.test_network_advanced_server_ops."
        "TestNetworkAdvancedServerOps.test_server_connectivity_live_migration"
    )
    assert re.search(nova.METADATA_METER_EXCLUDE_REGEXES[0], name)
    assert not re.search(
        nova.METADATA_METER_EXCLUDE_REGEXES[0], name.replace("live", "cold")
    )


@pytest.mark.parametrize(
    "version, expected",
    [((46, 2, 0), True), ((42, 0, 0), True), ((36, 0, 0), False), (None, False)],
)
def test_tempest_metadata_meter_version(monkeypatch, version, expected):
    monkeypatch.setattr(nova.core_utils, "tempest_version", lambda: version)
    assert nova._tempest_has_metadata_meter() is expected


def test_configure_tempest_skips_migrations_on_one_compute(tmp_path, monkeypatch):
    configure = []
    monkeypatch.setattr(nova, "TEST_INCLUDE_REGEXES", [])
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "amd64")
    monkeypatch.setattr(nova.topology, "migrations_available", lambda: False)
    monkeypatch.setattr(
        nova.module_utils, "cfg_set", lambda *args: configure.append(args)
    )
    nova.configure_tempest(tmp_path / "tempest.conf")
    assert nova.TEST_INCLUDE_REGEXES == []
    assert configure == []


@pytest.mark.parametrize(
    "test_id, selected",
    [
        (
            "tempest.api.compute.admin.test_migrations.MigrationsAdminTest"
            ".test_cold_migration[id-4bf0be52,compute]",
            True,
        ),
        (
            "tempest.api.compute.admin.test_live_migration.LiveMigrationTest"
            ".test_volume_backed_live_migration[id-5071cf17,volume]",
            True,
        ),
        (
            "tempest.api.compute.servers.test_server_actions.ServerActionsTestJSON"
            ".test_resize_server_revert[id-c03aab19]",
            True,
        ),
        (
            "tempest.api.compute.servers.test_server_actions.ServerActionsTestJSON"
            ".test_resize_server_revert_with_volume_attached[id-fbbf075f,volume]",
            False,
        ),
        (
            "tempest.scenario.test_network_advanced_server_ops"
            ".TestNetworkAdvancedServerOps.test_server_connectivity_live_migration"
            "[compute,id-03fd1562,network,slow]",
            True,
        ),
        (
            "tempest.scenario.test_network_advanced_server_ops"
            ".TestNetworkAdvancedServerOps.test_server_connectivity_reboot"
            "[compute,id-7b6860c2,network]",
            False,
        ),
    ],
)
def test_migration_regexes_select_only_migration_tests(test_id, selected):
    pattern = re.compile("|".join(nova.MIGRATION_INCLUDE_REGEXES))
    assert bool(pattern.search(test_id)) is selected


def test_configure_tempest_keeps_reboot_tests_on_amd64(tmp_path, monkeypatch):
    monkeypatch.setattr(nova, "TEST_EXCLUDE_REGEXES", [])
    monkeypatch.setattr(nova.core_utils, "machine", lambda: "amd64")
    nova.configure_tempest(tmp_path / "tempest.conf")
    assert nova.TEST_EXCLUDE_REGEXES == []


def test_using_sudo_rs(monkeypatch):
    monkeypatch.setattr(
        nova.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["sudo", "-V"], returncode=0, stdout="", stderr="sudo-rs 0.2.8"
        ),
    )
    assert nova._using_sudo_rs() is True


def test_ensure_sudo_rs_rootwrap(tmp_path, monkeypatch):
    sudoers = tmp_path / "nova-rootwrap"
    rootwrap = tmp_path / "nova-rootwrap-bin"
    rootwrap.write_text("")
    run_calls = []
    warnings = []

    monkeypatch.setattr(nova, "NOVA_SUDOERS", sudoers)
    monkeypatch.setattr(nova, "NOVA_ROOTWRAP", rootwrap)
    monkeypatch.setattr(
        nova.core_utils,
        "run",
        lambda cmd, args=(), **_kwargs: run_calls.append((cmd, list(args))) or "",
    )
    monkeypatch.setattr(
        nova.core_utils,
        "warn_workaround",
        lambda subject, detail: warnings.append((subject, detail)),
    )

    nova._ensure_sudo_rs_rootwrap()

    assert sudoers.read_text() == "nova ALL = (root) NOPASSWD: /usr/bin/nova-rootwrap\n"
    assert sudoers.stat().st_mode & 0o777 == 0o440
    assert ("visudo", ["-cf", str(sudoers)]) in run_calls
    assert warnings


def test_ensure_metadata_site_when_missing(tmp_path, monkeypatch):
    sites_enabled = tmp_path / "sites-enabled"
    sites_available = tmp_path / "sites-available"
    sites_enabled.mkdir()
    site_path = sites_available / "regress-stack-nova-metadata.conf"
    run_calls = []
    warnings = []

    monkeypatch.setattr(nova, "APACHE_SITES_ENABLED", sites_enabled)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE", site_path)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE_NAME", site_path.name)
    monkeypatch.setattr(
        nova.core_utils,
        "run",
        lambda cmd, args=(), **_kwargs: run_calls.append((cmd, list(args))) or "",
    )
    monkeypatch.setattr(
        nova.core_utils,
        "warn_workaround",
        lambda subject, detail: warnings.append((subject, detail)),
    )

    nova._ensure_metadata_site()

    assert site_path.exists()
    assert (
        "/usr/lib/python3/dist-packages/nova/wsgi/metadata.py" in site_path.read_text()
    )
    assert "WSGIDaemonProcess nova-metadata" in site_path.read_text()
    assert ("a2ensite", [site_path.name]) in run_calls
    assert warnings


def test_ensure_metadata_site_is_noop_when_valid_site_exists(tmp_path, monkeypatch):
    sites_enabled = tmp_path / "sites-enabled"
    sites_available = tmp_path / "sites-available"
    sites_enabled.mkdir()
    sites_available.mkdir()
    site_path = sites_available / "regress-stack-nova-metadata.conf"
    (sites_enabled / "nova-metadata.conf").write_text(
        "Listen 8775\n"
        "WSGIScriptAlias / /usr/lib/python3/dist-packages/nova/wsgi/metadata.py\n"
        "WSGIDaemonProcess nova-metadata processes=1 threads=1 user=nova group=nova display-name=%{GROUP}\n"
        "WSGIProcessGroup nova-metadata\n"
    )
    run_calls = []

    monkeypatch.setattr(nova, "APACHE_SITES_ENABLED", sites_enabled)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE", site_path)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE_NAME", site_path.name)
    monkeypatch.setattr(
        nova.core_utils,
        "run",
        lambda cmd, args=(), **_kwargs: run_calls.append((cmd, list(args))) or "",
    )

    nova._ensure_metadata_site()

    assert run_calls == []


def test_ensure_metadata_site_rewrites_stale_managed_site(tmp_path, monkeypatch):
    sites_enabled = tmp_path / "sites-enabled"
    sites_available = tmp_path / "sites-available"
    sites_enabled.mkdir()
    sites_available.mkdir()
    site_path = sites_available / "regress-stack-nova-metadata.conf"
    site_path.write_text(
        "Listen 8775\n"
        "WSGIScriptAlias / /usr/lib/python3/dist-packages/nova/wsgi/metadata.py\n"
        "WSGIDaemonProcess nova-api processes=5 threads=1 user=nova group=nova display-name=%{GROUP}\n"
        "WSGIProcessGroup nova-api\n"
    )
    (sites_enabled / site_path.name).write_text(site_path.read_text())
    run_calls = []

    monkeypatch.setattr(nova, "APACHE_SITES_ENABLED", sites_enabled)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE", site_path)
    monkeypatch.setattr(nova, "NOVA_METADATA_SITE_NAME", site_path.name)
    monkeypatch.setattr(
        nova.core_utils,
        "run",
        lambda cmd, args=(), **_kwargs: run_calls.append((cmd, list(args))) or "",
    )

    nova._ensure_metadata_site()

    assert "WSGIDaemonProcess nova-metadata" in site_path.read_text()
    assert run_calls == []


def test_determine_packages_adds_spice_module_when_available(monkeypatch):
    monkeypatch.setattr(
        nova.core_apt, "get_cache", lambda: {nova.SPICE_MODULE_PACKAGE: object()}
    )
    assert nova.determine_packages() == [
        *nova.BASE_PACKAGES,
        nova.SPICE_MODULE_PACKAGE,
    ]


def test_determine_packages_without_spice_module(monkeypatch):
    monkeypatch.setattr(nova.core_apt, "get_cache", lambda: {})
    assert nova.determine_packages() == nova.BASE_PACKAGES


def _mock_lscpu(monkeypatch, architecture, vendor_id, flags=""):
    output = {
        "lscpu": [
            {"field": "Architecture:", "data": architecture},
            {"field": "Vendor ID:", "data": vendor_id},
            {"field": "Flags:", "data": flags},
        ]
    }
    monkeypatch.setattr(
        nova.core_utils, "run", lambda *_args, **_kwargs: json.dumps(output)
    )


def test_hw_virt_supported_on_ppc64le(monkeypatch):
    _mock_lscpu(monkeypatch, "ppc64le", "IBM")
    assert nova._is_hw_virt_supported() is True


def test_hw_virt_supported_on_aarch64(monkeypatch):
    _mock_lscpu(monkeypatch, "aarch64", "Apple")
    assert nova._is_hw_virt_supported() is True


def test_virt_type_on_aarch64_follows_kvm_device(monkeypatch):
    _mock_lscpu(monkeypatch, "aarch64", "ARM")
    monkeypatch.setattr(nova, "_is_kvm_api_available", lambda: False)
    assert nova.virt_type() == "qemu"
    monkeypatch.setattr(nova, "_is_kvm_api_available", lambda: True)
    assert nova.virt_type() == "kvm"
