# Copyright 2026 - Canonical Ltd
# SPDX-License-Identifier: GPL-3.0-only

from __future__ import annotations

from collections.abc import Callable
import importlib
from pathlib import Path
import pwd
import re
import shutil

from regress_stack.core.deployment import Context
from regress_stack.modules import keystone, neutron, utils
from regress_stack.multinode import common, coordination


CONFIGS = {
    "barbican": "/etc/barbican/barbican.conf",
    "cinder": "/etc/cinder/cinder.conf",
    "heat": "/etc/heat/heat.conf",
    "magnum": "/etc/magnum/magnum.conf",
    "neutron": "/etc/neutron/neutron.conf",
    "nova": "/etc/nova/nova.conf",
    "watcher": "/etc/watcher/watcher.conf",
}


def stop_unconfigured() -> None:
    # Package postinsts start daemons before they have usable configuration.
    # Their restart loops pull RabbitMQ back up while its cookie is replaced.
    units = common.run(
        "systemctl", ["list-unit-files", "--type=service", "--no-legend", "--plain"]
    )
    pending = []
    for line in units.splitlines():
        unit = line.split()[0]
        module = unit.split("-", 1)[0].removesuffix(".service")
        if module in CONFIGS and not common.done(f"service-{module}"):
            pending.append(unit)
    if pending:
        common.run("systemctl", ["stop", *pending])


APACHE_CONFIG_DIRS = (
    Path("/etc/apache2/sites-available"),
    Path("/etc/apache2/conf-available"),
)


def limit_wsgi_workers(name: str) -> None:
    # Service worker options do not control mod_wsgi process counts.
    for directory in APACHE_CONFIG_DIRS:
        for config in directory.glob("*.conf"):
            original = config.read_text()
            lines = []
            for line in original.splitlines(keepends=True):
                fields = line.split()
                if (
                    len(fields) > 2
                    and fields[0] == "WSGIDaemonProcess"
                    and (fields[1] == name or fields[1].startswith(name + "-"))
                ):
                    line = re.sub(r"(?<!\S)processes=\d+(?=\s|$)", "processes=1", line)
                lines.append(line)
            updated = "".join(lines)
            if updated != original:
                config.write_text(updated)


def configure(name: str) -> None:
    """Configure a service module with the multinode options around its setup."""
    prepare(name)
    importlib.import_module(f"regress_stack.modules.{name}").setup()
    finish(name)


def prepare(name: str) -> None:
    """Set multinode options before the existing module configures and starts."""
    context = common.context()
    if context.is_controller:
        limit_wsgi_workers(name)
    if name in CONFIGS:
        utils.cfg_set(
            CONFIGS[name],
            ("DEFAULT", "host", context.local.name),
            ("oslo_messaging_rabbit", "rabbit_quorum_queue", "true"),
            ("oslo_messaging_rabbit", "amqp_durable_queues", "true"),
        )
    if service_preparation := _PREPARATIONS.get(name):
        service_preparation(context)


def finish(name: str) -> None:
    if name == "neutron":
        neutron.setup_metadata_agent()
    elif name == "cinder":
        common.restart("cinder-volume")


def _prepare_keystone(context: Context) -> None:
    common.run("systemctl", ["start", "memcached"])
    for folder in ("fernet-keys", "credential-keys"):
        directory = Path("/etc/keystone") / folder
        directory.mkdir(parents=True, exist_ok=True)
        shutil.chown(directory, user="keystone", group="keystone")
        directory.chmod(0o700)
        for number in ("0", "1"):
            common.write(
                directory / number,
                context.secret(f"keystone/{folder}/{number}"),
                user="keystone",
            )


def _prepare_nova(context: Context) -> None:
    utils.cfg_set(
        CONFIGS["nova"], ("scheduler", "discover_hosts_in_cells_interval", "10")
    )
    if not context.runs_compute:
        return
    _configure_migration(context)
    common.run("systemctl", ["start", "libvirtd"])
    settings = [
        # Caracal's native os-vif driver opens OVSDB without privsep.
        # Its packaged vsctl driver uses the existing rootwrap helper.
        ("os_vif_ovs", "ovsdb_interface", "vsctl"),
        # Sources reach this host's libvirt and QEMU on the management network.
        ("libvirt", "live_migration_scheme", "tcp"),
        ("libvirt", "live_migration_inbound_addr", context.local.address),
    ]
    if "ceph" not in context.deployment.disabled_modules:
        settings.extend(
            (
                ("libvirt", "images_type", "rbd"),
                ("libvirt", "images_rbd_pool", "volumes"),
                ("libvirt", "images_rbd_ceph_conf", "/etc/ceph/ceph.conf"),
            )
        )
    utils.cfg_set(CONFIGS["nova"], *settings)


LIBVIRTD_CONF = Path("/etc/libvirt/libvirtd.conf")
LIBVIRT_TCP_DROPIN = Path(
    "/etc/systemd/system/libvirtd-tcp.socket.d/regress-stack.conf"
)


def _configure_migration(context: Context) -> None:
    if len(context.deployment.compute_nodes) >= 2:
        _allow_migration_ssh(context)
        _listen_for_live_migration(context)


def _allow_migration_ssh(context: Context) -> None:
    """Let nova on each compute run resize and migration commands on its peers.

    nova creates the instance directory on the destination and copies local
    instance files over SSH as its own user, with BatchMode on.
    """
    nova = pwd.getpwnam("nova")
    ssh = Path(nova.pw_dir) / ".ssh"
    ssh.mkdir(mode=0o700, exist_ok=True)
    shutil.chown(ssh, user="nova", group=nova.pw_gid)
    key = ssh / "id_ed25519"
    common.write(key, context.secret("nova/ssh-key"), user="nova")
    public = common.run("ssh-keygen", ["-y", "-f", str(key)]).strip()
    common.write(
        ssh / "authorized_keys",
        f'from="{context.deployment.management_cidr}",restrict {public}\n',
        user="nova",
    )
    # Peers join at different times, so their host keys are not known yet.
    # Accept a new key on first use and still reject a changed one.
    peers = " ".join(
        name
        for node in context.deployment.compute_nodes
        for name in (node.name, node.address)
    )
    common.write(
        ssh / "config",
        f"Host {peers}\n    StrictHostKeyChecking accept-new\n",
        user="nova",
    )
    # The package gives nova a nologin shell, which refuses every command.
    common.run("usermod", ["--shell", "/bin/sh", "nova"])


def _listen_for_live_migration(context: Context) -> None:
    """Accept libvirt connections from peer computes on the management address.

    The test network is private to the deployment, so libvirt accepts
    unauthenticated TCP there, as nova's default qemu+tcp migration URI needs.
    """
    original = LIBVIRTD_CONF.read_text()
    lines = [
        line for line in original.splitlines() if not re.match(r"\s*auth_tcp\s*=", line)
    ]
    LIBVIRTD_CONF.write_text("\n".join([*lines, 'auth_tcp = "none"']) + "\n")
    common.write(
        LIBVIRT_TCP_DROPIN,
        f"[Socket]\nListenStream=\nListenStream={context.local.address}:16509\n",
        mode=0o644,
    )
    common.run("systemctl", ["daemon-reload"])
    # libvirtd must not be running when a new listening socket is added.
    common.run("systemctl", ["stop", "libvirtd.service"])
    common.run("systemctl", ["enable", "--now", "libvirtd-tcp.socket"])


def _prepare_cinder(context: Context) -> None:
    utils.cfg_set(
        CONFIGS["cinder"],
        ("DEFAULT", "cluster", "regress-stack"),
        ("coordination", "backend_url", coordination.connection_url(context)),
        ("service_user", "send_service_user_token", "true"),
        *utils.dict_to_cfg_set_args(
            "service_user",
            keystone.account_dict("cinder", context.secret("keystone/cinder")),
        ),
    )


def _prepare_heat(context: Context) -> None:
    utils.cfg_set(
        CONFIGS["heat"],
        ("DEFAULT", "auth_encryption_key", context.secret("heat/auth_encryption_key")),
    )


_PREPARATIONS: dict[str, Callable[[Context], None]] = {
    "keystone": _prepare_keystone,
    "nova": _prepare_nova,
    "cinder": _prepare_cinder,
    "heat": _prepare_heat,
}
