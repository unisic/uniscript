"""Distribution independent tasks: Flatpak, Snap, tweaks, gaming."""

from __future__ import annotations

import asyncio
import os
import pwd
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from ..core.context import ExecContext
from ..core.probe import Probe
from ..core.runner import CommandFailed
from ..core.system import System
from ..core.tasks import (
    Category,
    Custom,
    Install,
    Note,
    Remove,
    Risk,
    Run,
    Shell,
    Step,
    Task,
    Unit,
    WriteFile,
)

FLATHUB_URL = "https://flathub.org/repo/flathub.flatpakrepo"

SYSCTL_PATH = "/etc/sysctl.d/99-uniscript.conf"
GAMING_SYSCTL_PATH = "/etc/sysctl.d/99-uniscript-gaming.conf"
GAMING_LIMITS_PATH = "/etc/security/limits.d/99-uniscript-gaming.conf"
IO_SCHEDULER_PATH = "/etc/udev/rules.d/60-uniscript-scheduler.rules"
JOURNALD_PATH = "/etc/systemd/journald.conf.d/99-uniscript.conf"
ZRAM_PATH = "/etc/systemd/zram-generator.conf"
RESOLVED_PATH = "/etc/systemd/resolved.conf.d/99-uniscript-dns.conf"
NOSNAP_PATH = "/etc/apt/preferences.d/99-uniscript-nosnap.pref"
MANGOHUD_PATH = "~/.config/MangoHud/MangoHud.conf"
SHELLS_PATH = "/etc/shells"
SHELL_ENV_FILE = ".config/environment.d/50-uniscript-shell.conf"

HELIUM_KEY = "/etc/apt/keyrings/helium.asc"
HELIUM_LIST = "/etc/apt/sources.list.d/helium.list"
HELIUM_KEY_URL = "https://raw.githubusercontent.com/imputnet/helium-linux/main/pubkey.asc"
HELIUM_APPIMAGE = ".local/bin/helium.AppImage"

STARSHIP_MARKER = "# uniscript: starship prompt"

HEADER = "# Written by uniscript. The original is kept in ~/.local/share/uniscript/backups.\n"


def by_family(
    system: System,
    *,
    rhel: list[str] | None = None,
    debian: list[str] | None = None,
    arch: list[str] | None = None,
    suse: list[str] | None = None,
    default: list[str] | None = None,
) -> list[str]:
    """Pick the package names that belong to this distribution family."""
    mapping = {"rhel": rhel, "debian": debian, "arch": arch, "suse": suse}
    return mapping.get(system.family) or default or []


# ---------------------------------------------------------------- Flatpak


def _flatpak_tasks(system: System) -> list[Task]:
    flatpak_packages = by_family(
        system,
        rhel=["flatpak"],
        debian=["flatpak"],
        arch=["flatpak"],
        suse=["flatpak"],
        default=["flatpak"],
    )
    plugin_packages = by_family(
        system,
        debian=["gnome-software-plugin-flatpak"] if "GNOME" in system.desktop.upper() else [],
        default=[],
    )

    tasks: list[Task] = [
        Task(
            id="flatpak-flathub",
            title="Flatpak and the Flathub remote",
            summary="Installs flatpak and adds Flathub as a system wide remote.",
            category=Category.PACKAGING,
            details=[
                "Flathub is the largest repository of Flatpak applications.",
                "The remote is added system wide (--system), not only for the current user.",
                "Flathub applications run sandboxed and do not depend on the library versions "
                "installed in the system.",
            ],
            risk=Risk.SAFE,
            default=True,
            steps=[
                Install(flatpak_packages + plugin_packages, optional=True),
                Run(
                    [
                        "flatpak",
                        "remote-add",
                        "--if-not-exists",
                        "--system",
                        "flathub",
                        FLATHUB_URL,
                    ]
                ),
            ],
            detect=lambda probe, sys_: "flathub" in probe.flatpak_remotes,
        ),
        Task(
            id="flatpak-verified-subset",
            title="Flathub limited to verified applications",
            summary="Limits Flathub to packages published by the application authors themselves.",
            category=Category.PACKAGING,
            details=[
                "The 'verified' subset only shows applications confirmed by their authors.",
                "Third party packages disappear, including popular but unofficial ones.",
                "To revert: flatpak remote-modify --subset='' flathub",
            ],
            risk=Risk.MEDIUM,
            steps=[
                Run(["flatpak", "remote-modify", "--system", "--subset=verified", "flathub"]),
            ],
            available=lambda sys_: True,
        ),
        Task(
            id="flatpak-theme-access",
            title="Flatpak access to the system theme",
            summary=(
                "Lets Flatpak applications read the GTK configuration so they match the desktop."
            ),
            category=Category.PACKAGING,
            details=[
                "Without it Flatpak applications use the default Adwaita theme whatever the "
                "desktop is.",
                "Access is granted read only (:ro).",
            ],
            risk=Risk.SAFE,
            default=True,
            steps=[
                Run(
                    [
                        "flatpak",
                        "override",
                        "--system",
                        "--filesystem=xdg-config/gtk-3.0:ro",
                        "--filesystem=xdg-config/gtk-4.0:ro",
                        "--filesystem=/usr/share/themes:ro",
                        "--filesystem=xdg-data/themes:ro",
                        "--filesystem=xdg-data/icons:ro",
                    ]
                ),
            ],
        ),
    ]
    return tasks


def _flatpak_install(app_ids: list[str], remote: str = "flathub") -> Step:
    return Run(
        ["flatpak", "install", "--system", "-y", "--noninteractive", remote, *app_ids],
        timeout=3600.0,
    )


def _flatpak_uninstall(app_ids: list[str]) -> Step:
    return Run(["flatpak", "uninstall", "--system", "-y", *app_ids], timeout=600.0)


# ------------------------------------------------------------------- Snap


async def _purge_snaps(ctx: ExecContext) -> None:
    """Remove snaps in order, applications first, core last."""
    listing = await ctx.capture(["snap", "list"])
    names = [line.split()[0] for line in listing.splitlines()[1:] if line.split()]
    core_last = [
        n
        for n in names
        if n
        not in (
            "snapd",
            "core",
            "core18",
            "core20",
            "core22",
            "core24",
            "bare",
            "snapd-desktop-integration",
        )
    ]
    tail = [
        n
        for n in names
        if n
        in ("snapd-desktop-integration", "bare", "core24", "core22", "core20", "core18", "core")
    ]
    if not names:
        ctx.log("no snaps installed", "skip")
        return
    for name in core_last + tail:
        await ctx.run(["snap", "remove", "--purge", name], root=True, allow_fail=True)


def _snap_tasks(system: System) -> list[Task]:
    tasks: list[Task] = []

    if system.family == "debian":
        tasks.append(
            Task(
                id="snap-purge",
                title="Remove snapd and block it from coming back",
                summary=(
                    "Deletes every snap, removes snapd and blocks apt from installing it again."
                ),
                category=Category.PACKAGING,
                risk=Risk.MEDIUM,
                warning=(
                    "On Ubuntu, Firefox and Thunderbird are snaps. Remove snapd together with "
                    "the 'Firefox from the Mozilla repository' task, otherwise you end up "
                    "without a browser."
                ),
                details=[
                    "Order: applications, then the core packages, then snapd itself.",
                    f"The apt block goes to {NOSNAP_PATH} with Pin-Priority: -10.",
                    "The ~/snap directory and /var/cache/snapd are deleted.",
                    "To revert: delete the pin file and install snapd again.",
                ],
                steps=[
                    Custom("removes every installed snap in order", _purge_snaps),
                    Unit("snapd.service", "disable", now=True),
                    Unit("snapd.socket", "disable", now=True),
                    Unit("snapd.seeded.service", "disable", now=True),
                    Run(["apt-get", "purge", "-y", "snapd"], allow_fail=True),
                    Run(["rm", "-rf", "/var/cache/snapd", "/var/snap", "/snap"], allow_fail=True),
                    Custom(
                        "removes the ~/snap directory of the current user",
                        _remove_user_snap_dir,
                    ),
                    WriteFile(
                        NOSNAP_PATH,
                        _nosnap_pin,
                        "apt pin blocking the snapd package",
                    ),
                    Note("snapd removed. Replace snap applications with Flatpak or deb packages."),
                ],
                detect=lambda probe, sys_: (
                    "snapd" not in probe.installed_packages and Path(NOSNAP_PATH).exists()
                ),
                available=lambda sys_: sys_.family == "debian",
            )
        )

    tasks.append(
        Task(
            id="snap-install",
            title="Install snapd (not recommended)",
            summary="Adds snap support to a system that does not have it.",
            category=Category.PACKAGING,
            risk=Risk.HIGH,
            warning=(
                "Highly not recommended. Snap mounts every application as a separate loop "
                "device, slows down the first start of a program, updates in the background "
                "without asking, and outside Ubuntu it has a single proprietary store with no "
                "alternative. Flatpak does the same job better."
            ),
            details=[
                "Installs the snapd package and enables its systemd socket.",
                "Fedora and openSUSE additionally need the /snap symlink.",
                "If you are after applications outside the distribution repository, pick "
                "Flatpak instead.",
            ],
            steps=[
                Install(
                    by_family(
                        system,
                        rhel=["snapd"],
                        debian=["snapd"],
                        arch=["snapd"],
                        suse=["snapd"],
                        default=["snapd"],
                    )
                ),
                Unit("snapd.socket", "enable", now=True),
                Custom("creates the /snap symlink where the distribution needs it", _snap_symlink),
                Note("Log out and back in so the snap paths land in PATH."),
            ],
            detect=lambda probe, sys_: "snapd" in probe.installed_packages,
        )
    )
    return tasks


async def _remove_user_snap_dir(ctx: ExecContext) -> None:
    target = ctx.system.home / "snap"
    if not target.exists():
        ctx.log("no ~/snap directory", "skip")
        return
    await ctx.run(["rm", "-rf", str(target)], root=False, allow_fail=True)


async def _snap_symlink(ctx: ExecContext) -> None:
    if ctx.system.family == "debian":
        ctx.log("Debian and Ubuntu do not need the symlink", "skip")
        return
    if Path("/snap").exists():
        ctx.log("/snap already exists", "skip")
        return
    await ctx.run(["ln", "-s", "/var/lib/snapd/snap", "/snap"], root=True, allow_fail=True)


async def _nosnap_pin(ctx: ExecContext) -> str:
    return (
        HEADER + "# Blocks installing snapd, including as a dependency of another package.\n"
        "Package: snapd\n"
        "Pin: release a=*\n"
        "Pin-Priority: -10\n"
    )


# ------------------------------------------------------------------ Tweaks


async def _swap_devices(ctx: ExecContext) -> list[str]:
    content = await ctx.read_file("/proc/swaps") or ""
    return [line.split()[0] for line in content.splitlines()[1:] if line.split()]


async def _sysctl_content(ctx: ExecContext) -> str:
    devices = await _swap_devices(ctx)
    zram_only = bool(devices) and all(dev.startswith("/dev/zram") for dev in devices)
    if zram_only:
        swappiness, page_cluster = 150, 0
        reason = "swap lives in zram only, compression in RAM is cheap, so swap eagerly"
    elif devices:
        swappiness, page_cluster = 10, 3
        reason = "swap on disk, keep page movement down"
    else:
        swappiness, page_cluster = 60, 3
        reason = "no swap, kernel default"

    return (
        HEADER + f"# {reason}\n"
        f"vm.swappiness = {swappiness}\n"
        f"vm.page-cluster = {page_cluster}\n"
        "\n"
        "# Evict directory and inode metadata from the cache less eagerly.\n"
        "vm.vfs_cache_pressure = 50\n"
        "\n"
        "# Smaller dirty page window, shorter stalls on large writes.\n"
        "vm.dirty_background_ratio = 5\n"
        "vm.dirty_ratio = 15\n"
        "\n"
        "# fq queueing and BBR: lower latency on a saturated link.\n"
        "net.core.default_qdisc = fq\n"
        "net.ipv4.tcp_congestion_control = bbr\n"
        "\n"
        "# Faster detection of broken TCP connections.\n"
        "net.ipv4.tcp_fastopen = 3\n"
        "\n"
        "# More inotify watches: IDEs and file synchronization need them.\n"
        "fs.inotify.max_user_watches = 524288\n"
        "fs.inotify.max_user_instances = 512\n"
    )


async def _gaming_sysctl_content(ctx: ExecContext) -> str:
    return (
        HEADER + "# Memory mapping limit. Game engines under Proton can exceed the default.\n"
        "vm.max_map_count = 2147483642\n"
        "\n"
        "# Split lock mitigation costs frames in some engines.\n"
        "kernel.split_lock_mitigate = 0\n"
    )


async def _gaming_limits_content(ctx: ExecContext) -> str:
    return (
        HEADER + "# Wine esync opens one file descriptor per synchronization object.\n"
        "*               soft    nofile          1048576\n"
        "*               hard    nofile          1048576\n"
    )


async def _io_scheduler_content(ctx: ExecContext) -> str:
    return (
        HEADER + "# NVMe has its own hardware queues, a software scheduler only gets in the way.\n"
        'ACTION=="add|change", KERNEL=="nvme[0-9]*n[0-9]*", ATTR{queue/scheduler}="none"\n'
        "\n"
        "# SATA SSD: mq-deadline. Spinning disk: bfq, which keeps the desktop responsive.\n"
        'ACTION=="add|change", KERNEL=="sd[a-z]", '
        'ATTR{queue/rotational}=="0", ATTR{queue/scheduler}="mq-deadline"\n'
        'ACTION=="add|change", KERNEL=="sd[a-z]", '
        'ATTR{queue/rotational}=="1", ATTR{queue/scheduler}="bfq"\n'
    )


async def _journald_content(ctx: ExecContext) -> str:
    return (
        HEADER + "[Journal]\n"
        "# The journal can grow to a few percent of the partition. Cap it at 500 MiB.\n"
        "SystemMaxUse=500M\n"
        "SystemMaxFileSize=50M\n"
        "SystemMaxFiles=10\n"
    )


async def _zram_content(ctx: ExecContext) -> str:
    total_gib = ctx.system.mem_total_kb / 1024 / 1024
    size_mb = int(min(total_gib, 8) * 1024)
    return (
        HEADER + "[zram0]\n"
        f"# Half of memory, at most 8 GiB. Detected {total_gib:.1f} GiB RAM.\n"
        f"zram-size = min(ram / 2, {size_mb})\n"
        "compression-algorithm = zstd\n"
        "swap-priority = 100\n"
        "fs-type = swap\n"
    )


async def _resolved_content(ctx: ExecContext) -> str:
    return (
        HEADER + "[Resolve]\n"
        "# Cloudflare and Quad9, opportunistic encryption: when the server has no DoT,\n"
        "# the query goes out unencrypted instead of failing.\n"
        "DNS=1.1.1.1#cloudflare-dns.com 9.9.9.9#dns.quad9.net\n"
        "FallbackDNS=1.0.0.1#cloudflare-dns.com 149.112.112.112#dns.quad9.net\n"
        "DNSOverTLS=opportunistic\n"
        "DNSSEC=allow-downgrade\n"
        "Cache=yes\n"
    )


async def _mangohud_content(ctx: ExecContext) -> str:
    return (
        "# Written by uniscript. Full option list: man mangohud\n"
        "fps\n"
        "frametime=0\n"
        "frame_timing=1\n"
        "gpu_stats\n"
        "gpu_temp\n"
        "gpu_load_change\n"
        "cpu_stats\n"
        "cpu_temp\n"
        "cpu_load_change\n"
        "ram\n"
        "vram\n"
        "position=top-left\n"
        "font_size=20\n"
        "background_alpha=0.4\n"
        "toggle_hud=Shift_R+F12\n"
        "toggle_logging=Shift_L+F2\n"
    )


def _tweak_tasks(system: System) -> list[Task]:
    zram_packages = by_family(
        system,
        rhel=["zram-generator-defaults"],
        debian=["systemd-zram-generator"],
        arch=["zram-generator"],
        suse=["zram-generator"],
        default=["zram-generator"],
    )

    tasks: list[Task] = [
        Task(
            id="tweak-sysctl",
            title="Kernel parameters: memory, disk, network",
            summary="Tunes swappiness, write buffers, network queueing and inotify limits.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            default=True,
            details=[
                "swappiness is picked automatically: one value for zram, another for swap on disk.",
                "BBR and fq cut latency on a fully saturated link.",
                "The inotify limits fix the usual 'too many open files' error in editors.",
                f"Everything lands in one file, {SYSCTL_PATH}, removable with a single rm.",
            ],
            steps=[
                WriteFile(SYSCTL_PATH, _sysctl_content, "vm, net and fs parameters"),
                Run(["sysctl", "--system"], allow_fail=True),
            ],
            detect=lambda probe, sys_: Path(SYSCTL_PATH).exists(),
        ),
        Task(
            id="tweak-zram",
            title="Compressed swap in RAM (zram)",
            summary="Sets up zram instead of, or next to, swap on disk.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            details=[
                "Size: half of memory, at most 8 GiB, zstd compression.",
                "Writes never reach the disk, so swap does not wear out the SSD.",
                "If the configuration file already exists the task is reported as done and "
                "your settings are left alone.",
            ],
            steps=[
                Install(zram_packages, optional=True),
                WriteFile(ZRAM_PATH, _zram_content, "the zram0 device"),
                Run(["systemctl", "daemon-reload"], allow_fail=True),
                Note("zram starts on the next boot."),
            ],
            detect=lambda probe, sys_: Path(ZRAM_PATH).exists(),
            available=lambda sys_: sys_.has_systemd,
        ),
        Task(
            id="tweak-io-scheduler",
            title="IO scheduler matched to the drive",
            summary="none for NVMe, mq-deadline for SATA SSDs, bfq for spinning disks.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            details=[
                "A udev rule, active from the next device attach or reboot.",
                "Dropping the scheduler on NVMe removes per request overhead.",
                f"File: {IO_SCHEDULER_PATH}.",
            ],
            steps=[
                WriteFile(IO_SCHEDULER_PATH, _io_scheduler_content, "udev rules for the scheduler"),
                Run(["udevadm", "control", "--reload-rules"], allow_fail=True),
                Run(["udevadm", "trigger", "--subsystem-match=block"], allow_fail=True),
            ],
            detect=lambda probe, sys_: Path(IO_SCHEDULER_PATH).exists(),
        ),
        Task(
            id="tweak-journald",
            title="Cap the size of the systemd journal",
            summary="The journal stops growing without a bound, capped at 500 MiB.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            default=True,
            details=[
                "By default journald takes up to 10 percent of the /var partition.",
                "Old entries are removed automatically once the limit is crossed.",
            ],
            steps=[
                WriteFile(JOURNALD_PATH, _journald_content, "journal limits"),
                Run(["systemctl", "restart", "systemd-journald"], allow_fail=True),
            ],
            detect=lambda probe, sys_: Path(JOURNALD_PATH).exists(),
            available=lambda sys_: sys_.has_systemd,
        ),
        Task(
            id="tweak-fstrim",
            title="Weekly SSD TRIM",
            summary="Enables fstrim.timer, which keeps SSD write performance up.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            default=True,
            details=["A one off systemd unit enable, no configuration file is touched."],
            steps=[Unit("fstrim.timer", "enable", now=True)],
            detect=lambda probe, sys_: probe.unit_enabled("fstrim.timer"),
            available=lambda sys_: sys_.has_systemd,
        ),
        Task(
            id="tweak-boot-wait-online",
            title="Shorter boot",
            summary="Disables NetworkManager-wait-online, which can add a dozen seconds.",
            category=Category.TWEAKS,
            risk=Risk.MEDIUM,
            details=[
                "The unit holds back network-online.target until an address is assigned.",
                "Disable it only when no service of yours has to start after the network is up.",
                "To revert: systemctl enable NetworkManager-wait-online.service",
            ],
            steps=[Unit("NetworkManager-wait-online.service", "disable", now=False)],
            detect=lambda probe, sys_: not probe.unit_enabled("NetworkManager-wait-online.service"),
            available=lambda sys_: sys_.has_systemd,
        ),
        Task(
            id="tweak-dns",
            title="Encrypted DNS through systemd-resolved",
            summary="Cloudflare and Quad9 with DNS over TLS in opportunistic mode.",
            category=Category.TWEAKS,
            risk=Risk.MEDIUM,
            warning=(
                "Switches DNS to an external provider. On a corporate or home network with a "
                "local name server this can break internal name resolution."
            ),
            details=[
                "Opportunistic mode: when TLS is unavailable the query goes out unencrypted "
                "instead of stalling traffic.",
                f"File: {RESOLVED_PATH}. To revert, delete it and restart systemd-resolved.",
            ],
            steps=[
                WriteFile(RESOLVED_PATH, _resolved_content, "resolver configuration"),
                Run(["systemctl", "restart", "systemd-resolved"], allow_fail=True),
            ],
            detect=lambda probe, sys_: Path(RESOLVED_PATH).exists(),
            available=lambda sys_: sys_.has_systemd,
        ),
        Task(
            id="tweak-firewall",
            title="Firewall enabled",
            summary="Starts firewalld or ufw, depending on the distribution.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            default=True,
            details=["The default zone rejects incoming connections, outgoing ones stay open."],
            steps=_firewall_steps(system),
            detect=lambda probe, sys_: (
                probe.unit_enabled("firewalld.service") or probe.unit_enabled("ufw.service")
            ),
        ),
    ]

    if system.is_portable:
        tasks.append(
            Task(
                id="tweak-power-laptop",
                title="Power profile for a laptop",
                summary="Installs power-profiles-daemon and selects the balanced profile.",
                category=Category.TWEAKS,
                risk=Risk.SAFE,
                details=[
                    "A portable chassis or a battery was detected.",
                    "GNOME and KDE support power-profiles-daemon with no extra configuration.",
                    "Do not install TLP alongside it, the two fight over the same settings.",
                ],
                steps=[
                    Install(["power-profiles-daemon"], optional=True),
                    Unit("power-profiles-daemon.service", "enable", now=True),
                ],
                detect=lambda probe, sys_: probe.unit_enabled("power-profiles-daemon.service"),
                available=lambda sys_: sys_.is_portable,
            )
        )

    if system.has("tuned-adm") or system.family in ("rhel", "suse"):
        profile = "balanced" if system.is_portable else "throughput-performance"
        chassis = "laptop" if system.is_portable else "desktop"
        tasks.append(
            Task(
                id="tweak-tuned",
                title=f"tuned profile: {profile}",
                summary="Enables the tuned daemon and selects a profile matching the machine.",
                category=Category.TWEAKS,
                risk=Risk.SAFE,
                details=[
                    f"Selected profile: {profile} (detected a {chassis}).",
                    "The profile can be changed later with tuned-adm profile <name>.",
                    "List of profiles: tuned-adm list",
                ],
                steps=[
                    Install(["tuned"], optional=True),
                    Unit("tuned.service", "enable", now=True),
                    Run(["tuned-adm", "profile", profile], allow_fail=True),
                ],
                detect=lambda probe, sys_: probe.unit_enabled("tuned.service"),
            )
        )

    tasks.append(
        Task(
            id="tweak-mitigations-off",
            title="Disable CPU mitigations (mitigations=off)",
            summary="Removes the Spectre and Meltdown mitigations from the kernel command line.",
            category=Category.TWEAKS,
            risk=Risk.HIGH,
            warning=(
                "This deliberately weakens security. A process in a browser or a virtual "
                "machine can read the memory of another process. Do this only on a machine "
                "with no sensitive data, offline, or used purely for games."
            ),
            details=[
                "The gain depends on the CPU: several to a dozen percent on older Intel "
                "parts, usually below the noise floor on recent AMD ones.",
                "To revert on Fedora: sudo grubby --update-kernel=ALL "
                "--remove-args='mitigations=off'",
                "To revert on Debian and Ubuntu: remove the entry from /etc/default/grub and "
                "run update-grub.",
            ],
            steps=_mitigations_steps(system),
            reboot=True,
            available=lambda sys_: sys_.family in ("rhel", "debian") or bool(sys_.has("grubby")),
        )
    )
    return tasks


def _firewall_steps(system: System) -> list[Step]:
    if system.family == "debian":
        return [
            Install(["ufw"], optional=True),
            Run(["ufw", "--force", "enable"], allow_fail=True),
        ]
    return [
        Install(["firewalld"], optional=True),
        Unit("firewalld.service", "enable", now=True),
    ]


def _mitigations_steps(system: System) -> list[Step]:
    if system.has("grubby"):
        return [
            Run(["grubby", "--update-kernel=ALL", "--args=mitigations=off"]),
            Note("The change takes effect after a reboot. Check with: cat /proc/cmdline"),
        ]
    if system.family == "debian":
        return [
            Custom(
                "appends mitigations=off to GRUB_CMDLINE_LINUX_DEFAULT",
                _debian_add_mitigations,
            ),
            Run(["update-grub"], allow_fail=False),
            Note("The change takes effect after a reboot. Check with: cat /proc/cmdline"),
        ]
    return [
        Note(
            "No supported bootloader was detected. Add mitigations=off to the kernel command "
            "line of your bootloader by hand."
        )
    ]


async def _debian_add_mitigations(ctx: ExecContext) -> None:
    path = "/etc/default/grub"
    current = await ctx.read_file(path)
    if current is None:
        ctx.log(f"no {path}, skipping", "warn")
        return
    if "mitigations=off" in current:
        ctx.log("the parameter is already there", "skip")
        return
    lines = current.splitlines()
    key = "GRUB_CMDLINE_LINUX_DEFAULT="
    for index, line in enumerate(lines):
        if line.startswith(key):
            value = line[len(key) :].strip().strip('"').strip()
            merged = f"{value} mitigations=off".strip()
            lines[index] = f'{key}"{merged}"'
            break
    else:
        lines.append(f'{key}"mitigations=off"')
    await ctx.write_file(path, "\n".join(lines) + "\n", root=True)


# ----------------------------------------------------------------- Gaming


def _gaming_tasks(system: System) -> list[Task]:
    return [
        Task(
            id="gaming-kernel-limits",
            title="Kernel limits for gaming",
            summary="vm.max_map_count and the open file limit that Proton and esync need.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=[
                "Without a raised max_map_count some Proton games crash while loading.",
                "The nofile limit of 1048576 is required by esync in Wine.",
                f"Files: {GAMING_SYSCTL_PATH} and {GAMING_LIMITS_PATH}.",
            ],
            steps=[
                WriteFile(GAMING_SYSCTL_PATH, _gaming_sysctl_content, "memory limits for games"),
                WriteFile(GAMING_LIMITS_PATH, _gaming_limits_content, "file descriptor limit"),
                Run(["sysctl", "--system"], allow_fail=True),
                Note("The descriptor limit applies after you log in again."),
            ],
            detect=lambda probe, sys_: (
                Path(GAMING_SYSCTL_PATH).exists() and Path(GAMING_LIMITS_PATH).exists()
            ),
        ),
        Task(
            id="gaming-mangohud-config",
            title="MangoHud overlay configuration",
            summary="Sets up a readable overlay with FPS, temperatures and load.",
            category=Category.TWEAKS,
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=[
                "Right Shift with F12 toggles the overlay.",
                f"A user file: {MANGOHUD_PATH}, no root needed.",
                "To start a game with the overlay: mangohud %command% in the Steam launch options.",
            ],
            steps=[
                WriteFile(
                    MANGOHUD_PATH,
                    _mangohud_content,
                    "overlay settings",
                    root=False,
                ),
            ],
            detect=lambda probe, sys_: (sys_.home / ".config/MangoHud/MangoHud.conf").exists(),
        ),
        Task(
            id="gaming-protonup",
            title="ProtonUp-Qt for managing Proton GE",
            summary=(
                "Installs the tool that downloads Proton GE and Wine GE for Steam, Lutris "
                "and Heroic."
            ),
            category=Category.APPS,
            subcategory="Gaming",
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=[
                "Proton GE carries patches and codecs that are missing from Valve's Proton.",
                "After installing, start ProtonUp-Qt, pick Steam and install the newest GE-Proton.",
                "In the game properties in Steam, select that version under Compatibility.",
            ],
            steps=[_flatpak_install(["net.davidotek.pupgui2"])],
            detect=lambda probe, sys_: probe.has_flatpak_app("net.davidotek.pupgui2"),
        ),
        Task(
            id="gaming-protonplus",
            title="ProtonPlus for managing Proton GE",
            summary=(
                "A GTK manager for Proton and Wine builds, for Steam, Lutris, Heroic "
                "and Bottles."
            ),
            category=Category.APPS,
            subcategory="Gaming",
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=[
                "Does the same job as ProtonUp-Qt; one of the two is enough.",
                "Downloads and updates Proton GE, Wine GE and other compatibility tools.",
            ],
            steps=[_flatpak_install(["com.vysp3r.ProtonPlus"])],
            detect=lambda probe, sys_: probe.has_flatpak_app("com.vysp3r.ProtonPlus"),
        ),
        Task(
            id="gaming-heroic",
            title="Heroic Games Launcher",
            summary="A client for the Epic Games Store, GOG and Amazon Games.",
            category=Category.APPS,
            subcategory="Gaming",
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=["The Flatpak build, independent of the system libraries."],
            steps=[_flatpak_install(["com.heroicgameslauncher.hgl"])],
            detect=lambda probe, sys_: probe.has_flatpak_app("com.heroicgameslauncher.hgl"),
        ),
        Task(
            id="gaming-bottles",
            title="Bottles",
            summary="Manages Wine prefixes for programs outside Steam.",
            category=Category.APPS,
            subcategory="Gaming",
            risk=Risk.SAFE,
            tags=frozenset({"gaming"}),
            details=["Useful for launchers that neither Heroic nor Lutris handles."],
            steps=[_flatpak_install(["com.usebottles.bottles"])],
            detect=lambda probe, sys_: probe.has_flatpak_app("com.usebottles.bottles"),
        ),
    ]


# ------------------------------------------------------------ Shell


async def _shell_path(ctx: ExecContext, name: str) -> str | None:
    """Absolute path of an installed shell, or None when it is not there."""
    found = (await ctx.capture(["sh", "-c", f"command -v {name}"], timeout=15.0)).strip()
    return found if found.startswith("/") else None


async def _register_shell(ctx: ExecContext, target: str) -> None:
    """Add the shell to /etc/shells, which chsh and some services read."""
    content = await ctx.read_file(SHELLS_PATH)
    if content is None:
        ctx.log(f"{SHELLS_PATH} is missing, skipping the registration", "warn")
        return
    if any(line.strip() == target for line in content.splitlines()):
        return
    await ctx.write_file(SHELLS_PATH, content.rstrip("\n") + f"\n{target}\n", root=True)


def _same_shell(left: str, right: str) -> bool:
    return os.path.realpath(left) == os.path.realpath(right)


async def _passwd_shell(user: str) -> str | None:
    """The shell recorded for the user right now, read straight from the passwd database.

    Not Probe.login_shell: that one is cached for the whole run, and this has
    to see the entry chsh has just written. In a thread because an NSS backend
    can be a network lookup, and this runs on the interface's event loop.
    """
    try:
        entry = await asyncio.to_thread(pwd.getpwnam, user)
    except KeyError:
        return None
    return entry.pw_shell or None


async def _manager_shell(ctx: ExecContext) -> str | None:
    """SHELL as the systemd user manager still has it, or None when unavailable."""
    output = await ctx.capture(["systemctl", "--user", "show-environment"], timeout=15.0)
    for line in output.splitlines():
        if line.startswith("SHELL="):
            return line.removeprefix("SHELL=")
    return None


async def _sync_session_shell(ctx: ExecContext, target: str) -> None:
    """Point $SHELL at the new shell, not only the passwd entry.

    Terminal emulators ask $SHELL before they ask the passwd database, and
    $SHELL is captured once, when the session starts. On a systemd desktop the
    user manager usually outlives a logout, so it hands the stale value to
    every program started afterwards. Without this the passwd entry is correct
    while every new terminal keeps opening the old shell.
    """
    if ctx.system.is_root:
        ctx.note(
            "uniscript is running as root, so $SHELL was left alone. Only the passwd entry "
            f"of {ctx.system.user} was changed."
        )
        return

    await ctx.write_file(
        ctx.system.home / SHELL_ENV_FILE,
        f"{HEADER}SHELL={target}\n",
        root=False,
    )
    if ctx.system.has_systemd and ctx.system.has("systemctl"):
        await ctx.run(
            ["systemctl", "--user", "set-environment", f"SHELL={target}"],
            root=False,
            allow_fail=True,
            quiet=True,
        )

    if ctx.dry_run:
        return
    stale: list[str] = []
    live = os.environ.get("SHELL", "")
    if live and not _same_shell(live, target):
        stale.append(f"this terminal has SHELL={live}")
    # Read back rather than assumed: set-environment is allowed to fail, and
    # a manager that kept the old value is the whole reason for this note.
    manager = await _manager_shell(ctx)
    if manager and not _same_shell(manager, target):
        stale.append(f"the systemd user manager still has SHELL={manager}")
    if stale:
        ctx.note(
            f"The login shell is {target} from the next login on, but {' and '.join(stale)}. "
            "Programs already running keep the old one, and a desktop logout often leaves the "
            "user manager alive with it. Reboot to be sure."
        )


def _switch_shell(name: str) -> Callable[[ExecContext], Awaitable[None]]:
    """Set the login shell of the invoking user, through chsh or usermod."""

    async def switch(ctx: ExecContext) -> None:
        user = ctx.system.user
        if user in ("", "unknown"):
            ctx.log("the user name could not be determined, the login shell is unchanged", "warn")
            return
        target = await _shell_path(ctx, name)
        if target is None:
            if ctx.dry_run:
                ctx.log(f"$ sudo chsh -s <path to {name}> {user}", "dry")
                ctx.log(f"$ systemctl --user set-environment SHELL=<path to {name}>", "dry")
            else:
                ctx.log(f"{name} was not found in PATH, the login shell is unchanged", "warn")
            return

        current = await _passwd_shell(user) or ctx.probe.login_shell
        if current and _same_shell(current, target):
            ctx.log(f"the passwd entry is already {current}", "skip")
        else:
            await _register_shell(ctx, target)
            argv = (
                ["chsh", "-s", target, user]
                if ctx.system.has("chsh")
                else ["usermod", "-s", target, user]
            )
            await ctx.run(argv, root=True)
            if not ctx.dry_run:
                # chsh can exit 0 and change nothing (a PAM refusal, a shell
                # missing from /etc/shells), and a task that reports "done"
                # without checking is how a login shell silently stays put.
                written = await _passwd_shell(user)
                if written is None or not _same_shell(written, target):
                    raise CommandFailed(
                        argv,
                        1,
                        [f"the passwd entry of {user} still reads {written or 'nothing'}"],
                    )
        # Runs even when the passwd entry already matched: that is the case
        # where the shell was set earlier and only $SHELL stayed behind.
        await _sync_session_shell(ctx, target)

    return switch


def _starship_init_line(shell: str) -> tuple[str, str] | None:
    """The startup file of a shell and the line that starts starship in it."""
    lines = {
        "bash": (
            "~/.bashrc",
            'command -v starship >/dev/null 2>&1 && eval "$(starship init bash)"',
        ),
        "zsh": (
            "~/.zshrc",
            'command -v starship >/dev/null 2>&1 && eval "$(starship init zsh)"',
        ),
        "fish": (
            "~/.config/fish/config.fish",
            "if type -q starship\n    starship init fish | source\nend",
        ),
    }
    return lines.get(shell)


def _starship_target(system: System, login_shell: str) -> tuple[Path, str] | None:
    entry = _starship_init_line(Path(login_shell).name)
    if entry is None:
        return None
    relative, line = entry
    return system.home / relative[2:], line


async def _add_starship_init(ctx: ExecContext) -> None:
    shell = Path(ctx.probe.login_shell).name or "bash"
    target = _starship_target(ctx.system, ctx.probe.login_shell)
    if target is None:
        ctx.note(
            f"Unknown login shell ({shell}): add the starship init line to its startup file "
            "yourself, see starship.rs."
        )
        return
    path, line = target
    current = await ctx.read_file(path) or ""
    if STARSHIP_MARKER in current:
        ctx.log(f"{path} already starts starship", "skip")
        return
    separator = "" if not current or current.endswith("\n") else "\n"
    await ctx.write_file(
        path,
        f"{current}{separator}\n{STARSHIP_MARKER}\n{line}\n",
        root=False,
    )


def _starship_applied(probe: Probe, system: System) -> bool:
    target = _starship_target(system, probe.login_shell)
    return target is not None and probe.file_contains(target[0], STARSHIP_MARKER)


def _shell_tasks(system: System) -> list[Task]:
    switch_details = [
        "The change goes through chsh (or usermod when chsh is missing), for the user who "
        "started uniscript, never for root.",
        "If the shell is not listed in /etc/shells yet, it is added there first. The original "
        "file is backed up.",
        "The passwd entry is read back afterwards, so a chsh that changed nothing is reported "
        "as a failure instead of as done.",
        f"Terminals read $SHELL before the passwd entry, so ~/{SHELL_ENV_FILE} is written and "
        "the systemd user manager is updated as well. Programs already running keep the old "
        "shell until you log out, and a desktop logout does not always end the user manager.",
        "Try the shell with its own name first, before you make it the login shell.",
    ]

    return [
        Task(
            id="shell-zsh",
            title="zsh as the login shell",
            summary="Installs zsh and makes it the login shell for your account.",
            category=Category.SHELL,
            risk=Risk.MEDIUM,
            details=[
                "zsh is compatible with bash scripts and adds better completion and history.",
                "Frameworks like oh-my-zsh install on top of it, uniscript does not install them.",
                *switch_details,
            ],
            steps=[
                Install(["zsh"], optional=True),
                Custom("sets zsh as the login shell and points $SHELL at it", _switch_shell("zsh")),
            ],
            detect=lambda probe, sys_: Path(probe.login_shell).name == "zsh",
        ),
        Task(
            id="shell-fish",
            title="fish as the login shell",
            summary="Installs fish and makes it the login shell for your account.",
            category=Category.SHELL,
            risk=Risk.MEDIUM,
            warning=(
                "fish is not POSIX compatible. Scripts starting with #!/bin/sh keep working, "
                "but a snippet copied from the internet and pasted into the prompt often will "
                "not."
            ),
            details=[
                "fish has completion from man pages and history based suggestions with no setup.",
                "It is a poor fit if you paste shell one-liners from documentation a lot.",
                *switch_details,
            ],
            steps=[
                Install(["fish"], optional=True),
                Custom(
                    "sets fish as the login shell and points $SHELL at it",
                    _switch_shell("fish"),
                ),
            ],
            detect=lambda probe, sys_: Path(probe.login_shell).name == "fish",
        ),
        Task(
            id="shell-bash",
            title="Back to bash",
            summary="Restores bash as the login shell.",
            category=Category.SHELL,
            risk=Risk.SAFE,
            details=[
                "The way back out of zsh or fish.",
                "bash is present on every distribution here, nothing is installed.",
                *switch_details,
            ],
            steps=[
                Custom(
                    "sets bash as the login shell and points $SHELL at it",
                    _switch_shell("bash"),
                )
            ],
            detect=lambda probe, sys_: Path(probe.login_shell).name == "bash",
        ),
        Task(
            id="shell-starship",
            title="starship prompt",
            summary="A prompt showing the git branch, the language version and the exit code.",
            category=Category.SHELL,
            risk=Risk.SAFE,
            details=[
                "One prompt for bash, zsh and fish, configured in ~/.config/starship.toml.",
                "The startup line is added to the file of your current login shell, guarded by a "
                "check for the binary, so a missing starship cannot break the shell.",
                "If the package is not in your repositories, the install step is skipped and the "
                "install instructions are at starship.rs.",
            ],
            steps=[
                Install(["starship"], optional=True),
                Custom(
                    "adds the starship init to the shell startup file",
                    _add_starship_init,
                    root=False,
                ),
                Note("The prompt appears in a newly opened terminal."),
            ],
            detect=_starship_applied,
        ),
    ]


# ----------------------------------------------------------- Applications


@dataclass(frozen=True)
class NativeRequirement:
    """An extra repository the system package needs, checked before installing."""

    title: str
    task_title: str
    check: list[str]  # exits 0 when the repository is already enabled


@dataclass
class SourceInstall(Step):
    """Install from the system repositories by default, or from Flathub.

    The per-task choice arrives through ctx.inputs ("flatpak" switches to
    Flathub): the f key in the TUI, the source toggle in the GUI, or
    --input <task-id>=flatpak without an interface.
    """

    flatpak_id: str
    packages: list[str]
    requires: NativeRequirement | None = None

    def __post_init__(self) -> None:
        self._flatpak = _flatpak_install([self.flatpak_id])
        self._native = Install(self.packages)

    def preview(self, system: System) -> list[str]:
        native = " ".join(self._native.preview(system))
        flatpak = " ".join(self._flatpak.preview(system))
        lines = [native, f"or as a Flatpak: {flatpak}"]
        if self.requires is not None:
            lines.append(
                f"   the system package needs {self.requires.title}; "
                f"the '{self.requires.task_title}' task enables it"
            )
        return lines

    async def run(self, ctx: ExecContext) -> None:
        if ctx.inputs.get(ctx.current_task_id) == "flatpak":
            await self._flatpak.run(ctx)
            return
        if self.requires is not None and not await ctx.capture(self.requires.check):
            # The check command is read only, so it runs even in dry-run mode.
            message = (
                f"{self.requires.title} is not enabled; "
                f"run the '{self.requires.task_title}' task first"
            )
            if ctx.dry_run:
                ctx.log(f"a live run would stop here: {message}", "warn")
            else:
                raise CommandFailed(self.requires.check, 1, [message])
        await self._native.run(ctx)


@dataclass
class SourceRemove(Step):
    """Remove whichever form of the application is actually installed."""

    flatpak_id: str
    packages: list[str]

    def preview(self, system: System) -> list[str]:
        prefix = "" if system.is_root else "sudo "
        lines = [
            f"{prefix}flatpak uninstall --system -y {self.flatpak_id}"
            "   (when installed as Flatpak)"
        ]
        pm = system.package_manager
        if pm is not None:
            lines.append(
                prefix
                + " ".join(pm.remove_cmd(self.packages))
                + "   (when installed as a system package)"
            )
        return lines

    async def run(self, ctx: ExecContext) -> None:
        removed = False
        if ctx.probe.has_flatpak_app(self.flatpak_id):
            await ctx.run(
                ["flatpak", "uninstall", "--system", "-y", self.flatpak_id],
                root=True,
                timeout=600.0,
            )
            removed = True
        pm = ctx.system.package_manager
        present = [p for p in self.packages if p in ctx.probe.installed_packages]
        if pm is not None and present:
            await ctx.run(pm.remove_cmd(present), root=True, timeout=900.0)
            removed = True
        if not removed:
            ctx.log("not installed in either form, nothing to remove", "skip")


def _native_app_packages(system: System) -> dict[str, list[str]]:
    """The system-repository names for the apps that exist outside Flathub.

    Same-name entries are verified across Fedora, Debian, Ubuntu, Arch and
    openSUSE (Repology); the rest differ per family or are missing from some
    (the Ubuntu Thunderbird deb is a snap shim, so the debian family is left
    out there; HandBrake and Discord on Fedora live in RPM Fusion, which
    becomes an explicit requirement rather than an exclusion).
    """
    same = [
        ("apps-vlc", "vlc"),
        ("apps-gimp", "gimp"),
        ("apps-inkscape", "inkscape"),
        ("apps-krita", "krita"),
        ("apps-blender", "blender"),
        ("apps-audacity", "audacity"),
        ("apps-kdenlive", "kdenlive"),
        ("apps-mpv", "mpv"),
        ("apps-qbittorrent", "qbittorrent"),
        ("apps-keepassxc", "keepassxc"),
        ("apps-flameshot", "flameshot"),
        ("apps-meld", "meld"),
        ("apps-darktable", "darktable"),
        ("apps-obs", "obs-studio"),
    ]
    mapping = {task_id: [name] for task_id, name in same}
    mapping["apps-libreoffice"] = by_family(
        system,
        rhel=["libreoffice"],
        debian=["libreoffice"],
        arch=["libreoffice-fresh"],
        suse=["libreoffice"],
    )
    mapping["apps-thunderbird"] = by_family(
        system,
        rhel=["thunderbird"],
        arch=["thunderbird"],
        suse=["MozillaThunderbird"],
    )
    mapping["apps-handbrake"] = by_family(
        system,
        rhel=["HandBrake-gui"],
        debian=["handbrake"],
        arch=["handbrake"],
    )
    # Fedora only: checked with dnf repoquery; RHEL clones and the other
    # families are not verified yet.
    fedora_only = [
        ("apps-discord", "discord"),
        ("apps-telegram", "telegram-desktop"),
        ("apps-chromium", "chromium"),
        ("apps-firefox", "firefox"),
        ("apps-godot", "godot"),
        ("apps-shotcut", "shotcut"),
        ("apps-foliate", "foliate"),
        ("apps-xournalpp", "xournalpp"),
        ("apps-bleachbit", "bleachbit"),
        ("apps-baobab", "baobab"),
        ("apps-ptyxis", "ptyxis"),
        ("apps-blackbox", "blackbox-terminal"),
        ("apps-boxes", "gnome-boxes"),
        ("apps-easyeffects", "easyeffects"),
        ("apps-remmina", "remmina"),
        ("apps-konsole", "konsole"),
        ("apps-gapless", "g4music"),
        ("apps-strawberry", "strawberry"),
        ("apps-elisa", "elisa-player"),
        ("apps-fooyin", "fooyin"),
    ]
    if system.os_id == "fedora":
        mapping.update((task_id, [name]) for task_id, name in fedora_only)
    return {task_id: names for task_id, names in mapping.items() if names}


def _native_requirements(system: System) -> dict[str, NativeRequirement]:
    """Apps whose system package sits in a repository uniscript has a task for."""
    if system.family != "rhel":
        return {}
    return {
        "apps-handbrake": NativeRequirement(
            title="RPM Fusion free",
            task_title="RPM Fusion repositories (free and nonfree)",
            check=["rpm", "-q", "rpmfusion-free-release"],
        ),
        "apps-discord": NativeRequirement(
            title="RPM Fusion nonfree",
            task_title="RPM Fusion repositories (free and nonfree)",
            check=["rpm", "-q", "rpmfusion-nonfree-release"],
        ),
        "apps-telegram": NativeRequirement(
            title="RPM Fusion free",
            task_title="RPM Fusion repositories (free and nonfree)",
            check=["rpm", "-q", "rpmfusion-free-release"],
        ),
    }


def _app_tasks(system: System) -> list[Task]:
    # Each application is its own task inside a subcategory, so the interface
    # can browse Applications the way linutil browses applications-setup:
    # a directory per group, one entry per program.
    groups: list[tuple[str, list[tuple[str, str, str, str, list[str]]]]] = [
        (
            "Browsers",
            [
                (
                    "apps-brave",
                    "Brave",
                    "com.brave.Browser",
                    "Chromium with an ad blocker built in.",
                    [],
                ),
                (
                    "apps-chromium",
                    "Chromium",
                    "org.chromium.Chromium",
                    "The plain upstream browser without Google's additions.",
                    [],
                ),
                (
                    "apps-librewolf",
                    "LibreWolf",
                    "io.gitlab.librewolf-community",
                    "Firefox with the telemetry stripped out.",
                    [],
                ),
                (
                    "apps-firefox",
                    "Firefox",
                    "org.mozilla.firefox",
                    "The standard Mozilla browser, packaged by Mozilla itself.",
                    [],
                ),
                (
                    "apps-vivaldi",
                    "Vivaldi",
                    "com.vivaldi.Vivaldi",
                    "A power user browser: tab tiling, notes and mail built in.",
                    [],
                ),
                (
                    "apps-zen",
                    "Zen Browser",
                    "app.zen_browser.zen",
                    "A Firefox fork with a compact, sidebar driven interface.",
                    [],
                ),
            ],
        ),
        (
            "Development",
            [
                (
                    "apps-vscode",
                    "Visual Studio Code",
                    "com.visualstudio.code",
                    "The original Microsoft build, with the full extension marketplace.",
                    [
                        "Includes Microsoft telemetry; VSCodium below is the same editor "
                        "without it.",
                        "The Flatpak sandbox can hide system toolchains; the SDK extensions "
                        "or a flatpak override may be needed for some languages.",
                    ],
                ),
                (
                    "apps-vscodium",
                    "VSCodium",
                    "com.vscodium.codium",
                    "VS Code built from source, without Microsoft branding and telemetry.",
                    ["Extensions come from open-vsx.org instead of the Microsoft marketplace."],
                ),
                (
                    "apps-intellij",
                    "IntelliJ IDEA Community",
                    "com.jetbrains.IntelliJ-IDEA-Community",
                    "The free JetBrains IDE for Java, Kotlin and Groovy.",
                    [],
                ),
                (
                    "apps-meld",
                    "Meld",
                    "org.gnome.meld",
                    "Visual diff and merge for files, directories and git.",
                    [],
                ),
                (
                    "apps-zed",
                    "Zed",
                    "dev.zed.Zed",
                    "A GPU accelerated code editor with collaboration built in.",
                    ["From the creators of Atom; language servers download on first use."],
                ),
                (
                    "apps-podman-desktop",
                    "Podman Desktop",
                    "io.podman_desktop.PodmanDesktop",
                    "A graphical manager for Podman and Docker containers.",
                    [],
                ),
                (
                    "apps-dbeaver",
                    "DBeaver Community",
                    "io.dbeaver.DBeaverCommunity",
                    "A database client for PostgreSQL, MySQL, SQLite and most others.",
                    [],
                ),
                (
                    "apps-bruno",
                    "Bruno",
                    "com.usebruno.Bruno",
                    "An API client in the Postman mould, with collections kept as files.",
                    [],
                ),
                (
                    "apps-godot",
                    "Godot",
                    "org.godotengine.Godot",
                    "An open source 2D and 3D game engine.",
                    [],
                ),
            ],
        ),
        (
            "Graphics and 3D",
            [
                (
                    "apps-gimp",
                    "GIMP",
                    "org.gimp.GIMP",
                    "Raster image editing, the free counterpart of Photoshop.",
                    [],
                ),
                (
                    "apps-inkscape",
                    "Inkscape",
                    "org.inkscape.Inkscape",
                    "Vector graphics and SVG editing.",
                    [],
                ),
                (
                    "apps-krita",
                    "Krita",
                    "org.kde.krita",
                    "Digital painting with brush engines built for artists.",
                    [],
                ),
                (
                    "apps-blender",
                    "Blender",
                    "org.blender.Blender",
                    "3D modelling, animation, sculpting and rendering.",
                    [],
                ),
                (
                    "apps-darktable",
                    "darktable",
                    "org.darktable.Darktable",
                    "RAW photo development and cataloguing, the Lightroom counterpart.",
                    [],
                ),
            ],
        ),
        (
            "Messengers",
            [
                (
                    "apps-discord",
                    "Discord",
                    "com.discordapp.Discord",
                    "Voice, video and text chat.",
                    ["Updated independently of the system."],
                ),
                (
                    "apps-signal",
                    "Signal",
                    "org.signal.Signal",
                    "End to end encrypted messenger, linked to the phone app.",
                    [],
                ),
                (
                    "apps-telegram",
                    "Telegram",
                    "org.telegram.desktop",
                    "The official Telegram desktop client.",
                    [],
                ),
                (
                    "apps-element",
                    "Element",
                    "im.riot.Riot",
                    "A Matrix client: federated, end to end encrypted rooms.",
                    [],
                ),
                (
                    "apps-slack",
                    "Slack",
                    "com.slack.Slack",
                    "The official Slack client.",
                    [],
                ),
                (
                    "apps-zoom",
                    "Zoom",
                    "us.zoom.Zoom",
                    "The official Zoom meetings client.",
                    [],
                ),
                (
                    "apps-thunderbird",
                    "Thunderbird",
                    "org.mozilla.Thunderbird",
                    "Mail, calendar and contacts in one Mozilla application.",
                    [],
                ),
            ],
        ),
        (
            "Multimedia",
            [
                (
                    "apps-easyeffects",
                    "Easy Effects",
                    "com.github.wwmm.easyeffects",
                    "Equalizer, noise reduction and other effects for PipeWire audio.",
                    [],
                ),
                (
                    "apps-vlc",
                    "VLC",
                    "org.videolan.VLC",
                    "Plays practically any format without adding system codecs.",
                    [],
                ),
                (
                    "apps-obs",
                    "OBS Studio",
                    "com.obsproject.Studio",
                    "Screen recording and streaming, with VAAPI and NVENC support.",
                    [],
                ),
                (
                    "apps-audacity",
                    "Audacity",
                    "org.audacityteam.Audacity",
                    "Audio recording and editing.",
                    [],
                ),
                (
                    "apps-kdenlive",
                    "Kdenlive",
                    "org.kde.kdenlive",
                    "Non linear video editing.",
                    [],
                ),
                (
                    "apps-handbrake",
                    "HandBrake",
                    "fr.handbrake.ghb",
                    "Transcodes video between formats, with presets per device.",
                    [],
                ),
                (
                    "apps-mpv",
                    "mpv",
                    "io.mpv.Mpv",
                    "A minimal, scriptable video player.",
                    [],
                ),
                (
                    "apps-shotcut",
                    "Shotcut",
                    "org.shotcut.Shotcut",
                    "A lighter video editor than Kdenlive, quicker to learn.",
                    [],
                ),
            ],
        ),
        (
            "Music players",
            [
                (
                    "apps-spotify",
                    "Spotify",
                    "com.spotify.Client",
                    "The official Spotify client.",
                    ["Needs a Spotify account to play anything."],
                ),
                (
                    "apps-ytmusic",
                    "YouTube Music",
                    "app.ytmdesktop.ytmdesktop",
                    "YTMDesktop, a desktop client for YouTube Music.",
                    [],
                ),
                (
                    "apps-cider",
                    "Cider",
                    "sh.cider.Cider",
                    "Paid: an Apple Music client, bought at cider.sh.",
                    [
                        "Cider itself costs money (taproom.cider.sh/purchase).",
                        "Needs an Apple Music subscription to play anything.",
                    ],
                ),
                (
                    "apps-amberol",
                    "Amberol",
                    "io.bassi.Amberol",
                    "Plays the local files you drop on it, and nothing else.",
                    [],
                ),
                (
                    "apps-gapless",
                    "Gapless",
                    "com.github.neithern.g4music",
                    "A light GTK player for large local collections, gapless playback.",
                    [],
                ),
                (
                    "apps-strawberry",
                    "Strawberry",
                    "org.strawberrymusicplayer.strawberry",
                    "A collection manager for audiophiles: tag editing, MusicBrainz tags, "
                    "bit-perfect output.",
                    [],
                ),
                (
                    "apps-elisa",
                    "Elisa",
                    "org.kde.elisa",
                    "KDE's music player for the local library and internet radio.",
                    [],
                ),
                (
                    "apps-tauon",
                    "Tauon",
                    "com.github.taiko2k.tauonmb",
                    "A fast player for big local libraries, also plays from Jellyfin, "
                    "Navidrome, Subsonic and Plex.",
                    [],
                ),
                (
                    "apps-fooyin",
                    "fooyin",
                    "org.fooyin.fooyin",
                    "A player built around customization: arrange the layout from a blank canvas.",
                    [],
                ),
                (
                    "apps-feishin",
                    "Feishin",
                    "org.jeffvli.feishin",
                    "A client for your own Jellyfin, Navidrome or OpenSubsonic server.",
                    ["Needs a music server to play from."],
                ),
                (
                    "apps-spotube",
                    "Spotube",
                    "com.github.KRTirtho.Spotube",
                    "An open source streaming client: music sources come from community plugins.",
                    [],
                ),
            ],
        ),
        (
            "Office and documents",
            [
                (
                    "apps-anki",
                    "Anki",
                    "net.ankiweb.Anki",
                    "Flashcards with spaced repetition, for learning anything by heart.",
                    [],
                ),
                (
                    "apps-libreoffice",
                    "LibreOffice",
                    "org.libreoffice.LibreOffice",
                    "The full office suite.",
                    ["The Flatpak is usually newer than the one in the repository."],
                ),
                (
                    "apps-foliate",
                    "Foliate",
                    "com.github.johnfactotum.Foliate",
                    "An ebook reader for EPUB and MOBI.",
                    [],
                ),
                (
                    "apps-onlyoffice",
                    "OnlyOffice",
                    "org.onlyoffice.desktopeditors",
                    "The office suite closest to the Microsoft Office file layouts.",
                    [],
                ),
                (
                    "apps-obsidian",
                    "Obsidian",
                    "md.obsidian.Obsidian",
                    "Markdown notes linked into a local knowledge graph.",
                    [],
                ),
                (
                    "apps-joplin",
                    "Joplin",
                    "net.cozic.joplin_desktop",
                    "Notes and to do lists with end to end encrypted sync.",
                    [],
                ),
                (
                    "apps-xournalpp",
                    "Xournal++",
                    "com.github.xournalpp.xournalpp",
                    "Handwritten notes and PDF annotation, made for pen input.",
                    [],
                ),
                (
                    "apps-zotero",
                    "Zotero",
                    "org.zotero.Zotero",
                    "Collects, organises and cites research sources.",
                    [],
                ),
            ],
        ),
        (
            "System tools",
            [
                (
                    "apps-boxes",
                    "GNOME Boxes",
                    "org.gnome.Boxes",
                    "Virtual machines in a few clicks: try a distribution without installing it.",
                    [],
                ),
                (
                    "apps-resources",
                    "Resources",
                    "net.nokyan.Resources",
                    "A system monitor: CPU, memory, GPU, disks, network and processes.",
                    [],
                ),
                (
                    "apps-missioncenter",
                    "Mission Center",
                    "io.missioncenter.MissionCenter",
                    "Shows CPU, GPU, disk and network load in one window.",
                    [],
                ),
                (
                    "apps-flatseal",
                    "Flatseal",
                    "com.github.tchx84.Flatseal",
                    "Edits what each Flatpak application may access: files, devices, network.",
                    [],
                ),
                (
                    "apps-warehouse",
                    "Warehouse",
                    "io.github.flattool.Warehouse",
                    "Manages installed Flatpaks: leftover data, pins, user overrides.",
                    [],
                ),
                (
                    "apps-gearlever",
                    "Gear Lever",
                    "it.mijorus.gearlever",
                    "Integrates AppImages into the menu and keeps them updated.",
                    [],
                ),
                (
                    "apps-bleachbit",
                    "BleachBit",
                    "org.bleachbit.BleachBit",
                    "Finds and clears caches, logs and leftovers per application.",
                    ["Read what a cleaner will touch before running it; deletions are final."],
                ),
                (
                    "apps-baobab",
                    "Disk Usage Analyzer",
                    "org.gnome.baobab",
                    "Shows which directories eat the disk, as rings or a treemap.",
                    [],
                ),
            ],
        ),
        (
            "Utilities",
            [
                (
                    "apps-impression",
                    "Impression",
                    "io.gitlab.adhami3310.Impression",
                    "Writes a downloaded system image to a USB drive.",
                    [],
                ),
                (
                    "apps-remmina",
                    "Remmina",
                    "org.remmina.Remmina",
                    "Remote desktop client: RDP, VNC and SSH.",
                    [],
                ),
                (
                    "apps-bitwarden",
                    "Bitwarden",
                    "com.bitwarden.desktop",
                    "A password manager with a free cloud sync account.",
                    [],
                ),
                (
                    "apps-keepassxc",
                    "KeePassXC",
                    "org.keepassxc.KeePassXC",
                    "An offline password manager; the database is a local file.",
                    [],
                ),
                (
                    "apps-flameshot",
                    "Flameshot",
                    "org.flameshot.Flameshot",
                    "Screenshots with on the spot arrows, blur and annotations.",
                    ["On Wayland it goes through the desktop portal; grant it once."],
                ),
                (
                    "apps-pikabackup",
                    "Pika Backup",
                    "org.gnome.World.PikaBackup",
                    "Scheduled, deduplicated backups built on borg.",
                    [],
                ),
                (
                    "apps-qbittorrent",
                    "qBittorrent",
                    "org.qbittorrent.qBittorrent",
                    "A BitTorrent client without ads.",
                    [],
                ),
                (
                    "apps-localsend",
                    "LocalSend",
                    "org.localsend.localsend_app",
                    "AirDrop style file sharing with phones and computers on the LAN.",
                    [],
                ),
            ],
        ),
        (
            "Terminals",
            [
                (
                    "apps-konsole",
                    "Konsole",
                    "org.kde.konsole",
                    "KDE's terminal: tabs, split views, profiles.",
                    [],
                ),
                (
                    "apps-ptyxis",
                    "Ptyxis",
                    "app.devsuite.Ptyxis",
                    "A GNOME terminal built for containers and host shells.",
                    ["A Flatpak terminal reaches the host shell through flatpak-spawn."],
                ),
                (
                    "apps-wezterm",
                    "WezTerm",
                    "org.wezfurlong.wezterm",
                    "GPU-accelerated, configured in Lua.",
                    ["A Flatpak terminal reaches the host shell through flatpak-spawn."],
                ),
                (
                    "apps-blackbox",
                    "Black Box",
                    "com.raggesilver.BlackBox",
                    "A GTK4 terminal with themes and tabs.",
                    ["A Flatpak terminal reaches the host shell through flatpak-spawn."],
                ),
            ],
        ),
    ]

    tasks: list[Task] = []
    natives = _native_app_packages(system)
    requirements = _native_requirements(system)
    for subcategory, apps in groups:
        for task_id, title, app_id, summary, details in apps:
            native = natives.get(task_id)
            if native:
                requires = requirements.get(task_id)
                steps: list[Step] = [SourceInstall(app_id, native, requires=requires)]
                undo: list[Step] = [SourceRemove(app_id, native)]
                extra = [
                    f"Source: the system repositories ({' '.join(native)}), or "
                    "Flathub when you switch the source.",
                    f"Application id: {app_id}",
                ]
                if requires is not None:
                    extra.insert(
                        1,
                        f"The system package comes from {requires.title}; the "
                        f"'{requires.task_title}' task has to run first (select both "
                        "and they run in the right order).",
                    )
                detect = (
                    lambda app, names: lambda probe, sys_: probe.has_flatpak_app(app)
                    or probe.has_any_package(*names)
                )(app_id, native)
            else:
                steps = [_flatpak_install([app_id])]
                undo = [_flatpak_uninstall([app_id])]
                extra = ["Source: Flathub.", f"Application id: {app_id}"]
                detect = (lambda app: lambda probe, sys_: probe.has_flatpak_app(app))(app_id)
            tasks.append(
                Task(
                    id=task_id,
                    title=title,
                    summary=summary,
                    category=Category.APPS,
                    subcategory=subcategory,
                    risk=Risk.SAFE,
                    details=[*details, *extra],
                    steps=steps,
                    undo_steps=undo,
                    detect=detect,
                    icon=FLATHUB_ICON.format(app_id),
                )
            )
    tasks.append(_helium_task(system))
    tasks.append(_unisic_task(system))
    tasks.append(_tuni_task(system))
    tasks.append(_unisend_task(system))
    tasks.append(_sonora_task(system))
    tasks.append(_rscode_task(system))
    tasks.append(_edunote_task(system))
    tasks.extend(_desktop_tool_tasks(system))
    tasks.extend(_terminal_tasks(system))
    return tasks


UNISIC_APPIMAGE = ".local/bin/unisic.AppImage"

_UNISIC_APPIMAGE_SCRIPT = f"""set -euo pipefail
test "$(uname -m)" = x86_64 || {{ echo "no Unisic build for $(uname -m)" >&2; exit 1; }}
mkdir -p "$HOME/.local/bin"
url=$(curl -fsSL https://api.github.com/repos/unisic/unisic/releases/latest \\
    | grep -o "\\"browser_download_url\\": *\\"[^\\"]*x86_64\\.AppImage\\"" \\
    | head -n 1 | cut -d '"' -f 4)
test -n "$url"
curl -fL --retry 3 -o "$HOME/{UNISIC_APPIMAGE}" "$url"
chmod +x "$HOME/{UNISIC_APPIMAGE}"
"""


def _unisic_task(system: System) -> Task:
    """Unisic per family: the developers' COPR on Fedora, else the AppImage."""
    details = [
        "Screenshots and screen recording: annotate before the capture, edit after, "
        "record GIF or video, OCR the text out of a shot.",
        "Wayland first, through the desktop portals; X11 works as well.",
    ]
    if system.family == "rhel":
        plugins = (
            ["dnf5-plugins"]
            if system.package_manager and system.package_manager.name == "dnf5"
            else ["dnf-plugins-core"]
        )
        return Task(
            id="apps-unisic",
            title="Unisic",
            summary="Screenshots and screen recording, from the developers' COPR repository.",
            category=Category.APPS,
            subcategory="Utilities",
            risk=Risk.MEDIUM,
            details=[
                *details,
                "Repository: COPR deandark/Unisic, run by the Unisic developers.",
                "Updates arrive through dnf together with the rest of the system.",
            ],
            steps=[
                Install(plugins, optional=True),
                Run(["dnf", "-y", "copr", "enable", "deandark/Unisic"]),
                Install(["unisic"]),
            ],
            undo_steps=[
                Remove(["unisic"]),
                Run(["dnf", "-y", "copr", "disable", "deandark/Unisic"], allow_fail=True),
            ],
            detect=lambda probe, sys_: probe.has_package("unisic"),
        )
    return Task(
        id="apps-unisic",
        title="Unisic",
        summary="Screenshots and screen recording, as the developers' AppImage.",
        category=Category.APPS,
        subcategory="Utilities",
        risk=Risk.MEDIUM,
        details=[
            *details,
            f"The newest release lands in ~/{UNISIC_APPIMAGE}; the AppImage updates itself.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
            "x86_64 only; there is no arm build yet.",
        ],
        steps=[
            Install(["curl"], optional=True),
            Shell(_UNISIC_APPIMAGE_SCRIPT, root=False),
            _gearlever_integrate(UNISIC_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("unisic", UNISIC_APPIMAGE),
        detect=_appimage_detect("unisic", UNISIC_APPIMAGE),
    )


TUNI_COPR = "debondor/Tuni"


def _tuni_release_script(pattern: str, install: str) -> str:
    """Download the newest Tuni release package and install it, as root."""
    return f"""set -euo pipefail
url=$(curl -fsSL https://api.github.com/repos/unisic/tuni/releases/latest \\
    | grep -o "\\"browser_download_url\\": *\\"[^\\"]*/{pattern}\\"" \\
    | head -n 1 | cut -d '"' -f 4)
test -n "$url"
dir=$(mktemp -d)
trap 'rm -rf "$dir"' EXIT
curl -fL --retry 3 -o "$dir/${{url##*/}}" "$url"
{install} "$dir/${{url##*/}}"
"""


def _tuni_task(system: System) -> Task:
    """Tuni per family: the developers' COPR on Fedora, else the release package."""
    common = dict(
        id="apps-tuni",
        title="Tuni",
        category=Category.APPS,
        subcategory="Terminals",
        risk=Risk.MEDIUM,
        detect=lambda probe, sys_: probe.has_package("tuni"),
        # Release packages exist for dnf, apt and pacman on x86_64 only.
        available=lambda sys_: sys_.architecture == "x86_64"
        and (sys_.os_id == "fedora" or sys_.family in ("debian", "arch")),
    )
    details = [
        "A native terminal workspace from the Unisic developers: split panes grouped "
        "into projects and tabs, a file tree, a git panel and a source editor beside "
        "the shells.",
    ]
    if system.family == "rhel":
        plugins = (
            ["dnf5-plugins"]
            if system.package_manager and system.package_manager.name == "dnf5"
            else ["dnf-plugins-core"]
        )
        return Task(
            **common,
            summary="A native terminal workspace, from the developers' COPR repository.",
            details=[
                *details,
                f"Repository: COPR {TUNI_COPR}, built for Fedora 44 and newer.",
                "Updates arrive through dnf together with the rest of the system.",
            ],
            steps=[
                Install(plugins, optional=True),
                Run(["dnf", "-y", "copr", "enable", TUNI_COPR]),
                Install(["tuni"]),
            ],
            undo_steps=[
                Remove(["tuni"]),
                Run(["dnf", "-y", "copr", "disable", TUNI_COPR], allow_fail=True),
            ],
        )
    if system.family == "arch":
        script = _tuni_release_script(
            r"tuni-[0-9][^\"]*-x86_64\.pkg\.tar\.zst", "pacman -U --noconfirm"
        )
    else:
        script = _tuni_release_script(r"tuni_[0-9][^\"]*_amd64\.deb", "apt-get install -y")
    return Task(
        **common,
        summary="A native terminal workspace, from the developers' release package.",
        details=[
            *details,
            "Installs the newest package from github.com/unisic/tuni/releases; "
            "Tuni offers its own updates afterwards.",
        ],
        steps=[Install(["curl"], optional=True), Shell(script)],
        undo_steps=[Remove(["tuni"])],
    )


def _github_appimage_script(repo: str, relative_path: str, pattern: str) -> str:
    """Download the newest AppImage of a GitHub release into the home directory.

    pattern is a grep regex for the asset name; $arch in it expands to
    x86_64 or aarch64 and $short to x64 or arm64, any other machine stops
    the script.
    """
    return f"""set -euo pipefail
arch=$(uname -m)
case "$arch" in x86_64) short=x64 ;; aarch64) short=arm64 ;; *) echo "no build for $arch" >&2; exit 1 ;; esac
mkdir -p "$HOME/.local/bin"
url=$(curl -fsSL https://api.github.com/repos/{repo}/releases/latest \\
    | grep -o "\\"browser_download_url\\": *\\"[^\\"]*/{pattern}\\"" \\
    | head -n 1 | cut -d '"' -f 4)
test -n "$url"
curl -fL --retry 3 -o "$HOME/{relative_path}" "$url"
chmod +x "$HOME/{relative_path}"
"""


UNISEND_APPIMAGE = ".local/bin/unisend.AppImage"


def _unisend_task(system: System) -> Task:
    return Task(
        id="apps-unisend",
        title="Unisend",
        summary="A Matrix chat client with Beeper's bridges, as the developers' AppImage.",
        category=Category.APPS,
        subcategory="Messengers",
        risk=Risk.MEDIUM,
        details=[
            "From the Unisic developers: Matrix, plus WhatsApp, Signal, Messenger and "
            "more through Beeper's bridges.",
            "Work in progress: expect rough edges.",
            f"The newest release lands in ~/{UNISEND_APPIMAGE}.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
            "x86_64 only.",
        ],
        steps=[
            Install(["curl"], optional=True),
            Shell(
                _github_appimage_script(
                    "unisic/unisend", UNISEND_APPIMAGE, r"Unisend-[^\"]*-x86_64\.AppImage"
                ),
                root=False,
            ),
            _gearlever_integrate(UNISEND_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("unisend", UNISEND_APPIMAGE),
        detect=_appimage_detect("unisend", UNISEND_APPIMAGE),
        available=lambda sys_: sys_.architecture == "x86_64",
    )


RSCODE_APPIMAGE = ".local/bin/rscode.AppImage"


def _rscode_task(system: System) -> Task:
    deps = by_family(
        system,
        rhel=["webkit2gtk4.1", "gtk3", "openssl-libs"],
        debian=["libwebkit2gtk-4.1-0", "libgtk-3-0t64", "libssl3t64"],
        arch=["webkit2gtk-4.1", "gtk3", "openssl"],
    )
    return Task(
        id="apps-rscode",
        title="RSCode",
        summary="Visual Studio Code rebuilt in Rust: the same editor, opens big projects faster.",
        category=Category.APPS,
        subcategory="Development",
        risk=Risk.MEDIUM,
        details=[
            "A port of VS Code 1.150 to native Rust; the extensions keep working.",
            "Linux builds are a preview: webviews only in X11 sessions, no self-update. "
            "Needs glibc 2.39 or newer (Fedora 40, Ubuntu 24.04, Debian 13).",
            "Not on Flathub, so it comes as the developers' AppImage, together with "
            "WebKitGTK 4.1, GTK 3 and OpenSSL 3 from the system repositories.",
            f"The newest release lands in ~/{RSCODE_APPIMAGE}.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
        ],
        steps=[
            Install(["curl", *deps], optional=True),
            Shell(
                _github_appimage_script(
                    "rokartur/rscode", RSCODE_APPIMAGE, r"RSCode-[^\"]*-linux-$short\.AppImage"
                ),
                root=False,
            ),
            _gearlever_integrate(RSCODE_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("rscode", RSCODE_APPIMAGE),
        detect=_appimage_detect("rscode", RSCODE_APPIMAGE),
        available=lambda sys_: sys_.architecture in ("x86_64", "aarch64"),
    )


def _terminal_tasks(system: System) -> list[Task]:
    """Terminals that only ship as system packages: none of them is on Flathub."""
    # Package names checked on repology.org; the same name in every family listed.
    native = [
        ("apps-alacritty", "Alacritty", "A fast GPU terminal configured in one TOML file.",
         "alacritty", ("rhel", "debian", "arch", "suse"),
         _RAW + "alacritty/alacritty/master/extra/logo/alacritty-term.svg"),
        ("apps-kitty", "kitty", "A GPU terminal with tabs, splits, images and its own extensions.",
         "kitty", ("rhel", "debian", "arch", "suse"),
         _RAW + "kovidgoyal/kitty/master/logo/kitty-128.png"),
        ("apps-foot", "foot", "A light, fast Wayland-only terminal.",
         "foot", ("rhel", "debian", "arch", "suse"),
         "https://codeberg.org/dnkl/foot/raw/branch/master/icons/hicolor/scalable/apps/foot.svg"),
        ("apps-gnome-console", "GNOME Console", "GNOME's simple terminal, the default on new GNOME.",
         "gnome-console", ("rhel", "debian", "arch", "suse"), None),
        ("apps-tilix", "Tilix", "A tiling terminal: split one window into many.",
         "tilix", ("rhel", "debian", "suse"),
         _RAW + "gnunn1/tilix/master/data/icons/hicolor/scalable/apps/com.gexperts.Tilix.svg"),
        ("apps-terminator", "Terminator", "Many terminals in a grid in one window.",
         "terminator", ("rhel", "debian", "arch", "suse"),
         _RAW + "gnome-terminator/terminator/master/data/icons/hicolor/scalable/apps/terminator.svg"),
    ]
    tasks = [
        Task(
            id=task_id,
            title=title,
            summary=summary,
            category=Category.APPS,
            subcategory="Terminals",
            details=[f"Source: the system repositories ({package}); not on Flathub."],
            steps=[Install([package])],
            undo_steps=[Remove([package])],
            detect=(lambda name: lambda probe, sys_: probe.has_package(name))(package),
            available=(lambda fams: lambda sys_: sys_.family in fams)(families),
            icon=icon,
        )
        for task_id, title, summary, package, families, icon in native
    ]
    tasks.append(_ghostty_task(system))
    return tasks


GHOSTTY_COPR = "scottames/ghostty"


def _ghostty_task(system: System) -> Task:
    """Ghostty: a COPR on Fedora, the distribution package on Arch and Tumbleweed."""
    common = dict(
        id="apps-ghostty",
        title="Ghostty",
        summary="A fast, native terminal with GPU rendering and sensible defaults.",
        category=Category.APPS,
        subcategory="Terminals",
        detect=lambda probe, sys_: probe.has_package("ghostty"),
        # Debian, Ubuntu and Leap have no package; the developers point to
        # community builds there, which this catalog does not ship.
        available=lambda sys_: sys_.os_id in ("fedora", "opensuse-tumbleweed")
        or sys_.family == "arch",
        icon=_RAW + "ghostty-org/ghostty/main/images/icons/icon_128.png",
    )
    if system.family == "rhel":
        plugins = (
            ["dnf5-plugins"]
            if system.package_manager and system.package_manager.name == "dnf5"
            else ["dnf-plugins-core"]
        )
        return Task(
            **common,
            risk=Risk.MEDIUM,
            details=[
                f"Fedora has no package yet; this enables COPR {GHOSTTY_COPR}, the "
                "community build the Ghostty documentation points Fedora users to.",
                "Updates arrive through dnf together with the rest of the system.",
            ],
            steps=[
                Install(plugins, optional=True),
                Run(["dnf", "-y", "copr", "enable", GHOSTTY_COPR]),
                Install(["ghostty"]),
            ],
            undo_steps=[
                Remove(["ghostty"]),
                Run(["dnf", "-y", "copr", "disable", GHOSTTY_COPR], allow_fail=True),
            ],
        )
    return Task(
        **common,
        details=["Source: the system repositories (ghostty)."],
        steps=[Install(["ghostty"])],
        undo_steps=[Remove(["ghostty"])],
    )


FLATHUB_ICON = "https://dl.flathub.org/repo/appstream/x86_64/icons/128x128/{}.png"
_RAW = "https://raw.githubusercontent.com/"
# Icons for the apps installed outside Flathub, from each project's repository.
_ICONS = {
    "apps-unisic": _RAW + "unisic/unisic/main/resources/icons/unisic.svg",
    "apps-tuni": _RAW + "unisic/tuni/main/data/icons/hicolor/scalable/apps/dev.unisic.Tuni.svg",
    "apps-unisend": _RAW
    + "unisic/unisend/main/packaging/linux/icons/hicolor/128x128/apps/dev.gpui.beeper.png",
    "apps-sonora": _RAW
    + "sonorahq/sonora/main/assets/linux/icons/hicolor/128x128/apps/sonora.png",
    "apps-rscode": _RAW + "rokartur/rscode/main/port/assets/icon.png",
    "apps-helium": _RAW + "imputnet/helium/main/resources/branding/app_icon/raw.png",
    "apps-kvantum": _RAW + "tsujan/Kvantum/master/Kvantum/kvantumpreview/data/kvantum.svg",
    "gaming-protonup": FLATHUB_ICON.format("net.davidotek.pupgui2"),
    "gaming-protonplus": FLATHUB_ICON.format("com.vysp3r.ProtonPlus"),
    "gaming-heroic": FLATHUB_ICON.format("com.heroicgameslauncher.hgl"),
    "gaming-bottles": FLATHUB_ICON.format("com.usebottles.bottles"),
    "apps-extension-manager": FLATHUB_ICON.format("com.mattjakeman.ExtensionManager"),
    # Gaming setup installs Steam first of all; its icon is the one people know.
    **dict.fromkeys(
        ["fedora-gaming", "apt-gaming", "arch-gaming", "suse-gaming"],
        FLATHUB_ICON.format("com.valvesoftware.Steam"),
    ),
}


def set_icons(tasks: list[Task]) -> None:
    for task in tasks:
        task.icon = task.icon or _ICONS.get(task.id)


EDUNOTE_APPIMAGE = ".local/bin/edunote.AppImage"


def _edunote_task(system: System) -> Task:
    return Task(
        id="apps-edunote",
        title="EduNote",
        summary="Study notes: handwriting on A4 pages, live Markdown, a PDF reader beside "
        "the note, flashcards.",
        category=Category.APPS,
        subcategory="Office and documents",
        risk=Risk.MEDIUM,
        details=[
            "Made for a tablet with a stylus and for the computer; PDF highlights and "
            "quotes, built-in OCR for scans, tasks, flashcards and an AI assistant.",
            "Not on Flathub, so it comes as the developer's AppImage from "
            "github.com/D3anDark/edunote-releases; it updates itself afterwards.",
            f"The newest release lands in ~/{EDUNOTE_APPIMAGE}.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
            "x86_64 only.",
        ],
        steps=[
            Install(["curl"], optional=True),
            Shell(
                _github_appimage_script(
                    "D3anDark/edunote-releases", EDUNOTE_APPIMAGE, r"EduNote-x86_64\.AppImage"
                ),
                root=False,
            ),
            _gearlever_integrate(EDUNOTE_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("edunote", EDUNOTE_APPIMAGE),
        detect=_appimage_detect("edunote", EDUNOTE_APPIMAGE),
        available=lambda sys_: sys_.architecture == "x86_64",
        icon="https://raw.githubusercontent.com/D3anDark/edunote-releases/main/icon.png",
    )


SONORA_APPIMAGE = ".local/bin/sonora.AppImage"


def _sonora_task(system: System) -> Task:
    return Task(
        id="apps-sonora",
        title="Sonora",
        summary="One player for Spotify, Apple Music, YouTube Music, Tidal, Deezer, "
        "Jellyfin, Plex, Subsonic and local files.",
        category=Category.APPS,
        subcategory="Music players",
        risk=Risk.MEDIUM,
        details=[
            "Parametric equalizer with AutoEQ profiles, synced lyrics, downloads and "
            "offline mode, Last.fm and ListenBrainz scrobbling. Site: sonorahq.org.",
            "Not on Flathub, so it comes as the developers' AppImage.",
            f"The newest release lands in ~/{SONORA_APPIMAGE}.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
        ],
        steps=[
            Install(["curl"], optional=True),
            Shell(
                _github_appimage_script(
                    "sonorahq/sonora", SONORA_APPIMAGE, r"sonora-v[^\"]*-$arch\.AppImage"
                ),
                root=False,
            ),
            _gearlever_integrate(SONORA_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("sonora", SONORA_APPIMAGE),
        detect=_appimage_detect("sonora", SONORA_APPIMAGE),
        available=lambda sys_: sys_.architecture in ("x86_64", "aarch64"),
    )


async def _helium_list_content(ctx: ExecContext) -> str:
    return (
        HEADER + f"deb [arch=amd64,arm64 signed-by={HELIUM_KEY}] "
        "https://pkg.helium.computer/deb stable main\n"
    )


_HELIUM_APPIMAGE_SCRIPT = f"""set -euo pipefail
case "$(uname -m)" in
    x86_64) suffix="x86_64" ;;
    aarch64) suffix="arm64" ;;
    *) echo "no Helium build for $(uname -m)" >&2; exit 1 ;;
esac
mkdir -p "$HOME/.local/bin"
url=$(curl -fsSL https://api.github.com/repos/imputnet/helium-linux/releases/latest \\
    | grep -o "\\"browser_download_url\\": *\\"[^\\"]*-$suffix\\.AppImage\\"" \\
    | head -n 1 | cut -d '"' -f 4)
test -n "$url"
curl -fL --retry 3 -o "$HOME/{HELIUM_APPIMAGE}" "$url"
chmod +x "$HOME/{HELIUM_APPIMAGE}"
"""


GEARLEVER_APP = "it.mijorus.gearlever"
GEARLEVER_FOLDER = "AppImages"  # the default managed folder, from its gschema


def _gearlever_integrate(relative_path: str) -> Step:
    """Hand a downloaded AppImage to Gear Lever, when Gear Lever is there.

    Integration moves the file into Gear Lever's managed folder, writes the
    menu entry and lets it watch for updates. Without Gear Lever the AppImage
    simply stays where it was downloaded.
    """

    async def action(ctx: ExecContext) -> None:
        if not ctx.probe.has_flatpak_app(GEARLEVER_APP):
            ctx.log("Gear Lever is not installed, the AppImage stays a plain file", "skip")
            return
        await ctx.run(
            [
                "flatpak",
                "run",
                GEARLEVER_APP,
                "--integrate",
                str(ctx.system.home / relative_path),
                "--yes",
                "--replace",
            ],
            root=False,
            allow_fail=True,
            timeout=300.0,
        )

    return Custom(
        "integrates the AppImage with Gear Lever (menu entry, updates) when it is installed",
        action,
        root=False,
    )


def _appimage_remove_steps(name: str, relative_path: str) -> list[Step]:
    """Delete the AppImage from both places it can live in.

    An unmatched glob stays literal and rm -f ignores a missing path, so the
    command succeeds whichever of the two locations the file ended up in.
    """
    return [
        Shell(
            f'rm -f "$HOME/{relative_path}" "$HOME/{GEARLEVER_FOLDER}"/*{name}*',
            root=False,
        ),
        Note(
            "If Gear Lever added a menu entry for it, open Gear Lever once to "
            "let it clean the entry up."
        ),
    ]


def _appimage_detect(name: str, relative_path: str) -> Callable[[Probe, System], bool]:
    """Installed either as the plain download or as a Gear Lever managed file.

    Gear Lever moves an integrated AppImage into ~/AppImages and lowercases
    the name, so the original path alone would read as "not installed".
    """

    def detect(probe: Probe, sys_: System) -> bool:
        if (sys_.home / relative_path).exists():
            return True
        folder = sys_.home / GEARLEVER_FOLDER
        if not folder.is_dir():
            return False
        return any(name in path.name.lower() for path in folder.iterdir())

    return detect


def _helium_task(system: System) -> Task:
    """Helium per family: COPR on Fedora, the deb repo on Debian, else AppImage.

    The developers refuse Flatpak on purpose (sandbox concerns), so every
    branch installs the build they publish themselves.
    """
    details = [
        "Chromium with the Google services stripped out and an ad blocker built in.",
        "There is no Flatpak: the developers consider the sandbox at odds with a "
        "browser's own; every branch here installs their own build.",
    ]
    if system.family == "rhel":
        plugins = (
            ["dnf5-plugins"]
            if system.package_manager and system.package_manager.name == "dnf5"
            else ["dnf-plugins-core"]
        )
        return Task(
            id="apps-helium",
            title="Helium",
            summary="A privacy first Chromium, from the developers' COPR repository.",
            category=Category.APPS,
            subcategory="Browsers",
            risk=Risk.MEDIUM,
            details=[
                *details,
                "Repository: COPR imput/helium, run by the Helium developers.",
                "Updates arrive through dnf together with the rest of the system.",
            ],
            steps=[
                Install(plugins, optional=True),
                Run(["dnf", "-y", "copr", "enable", "imput/helium"]),
                Install(["helium-bin"]),
            ],
            undo_steps=[
                Remove(["helium-bin"]),
                Run(["dnf", "-y", "copr", "disable", "imput/helium"], allow_fail=True),
            ],
            detect=lambda probe, sys_: probe.has_package("helium-bin"),
        )
    if system.family == "debian":
        return Task(
            id="apps-helium",
            title="Helium",
            summary="A privacy first Chromium, from the developers' apt repository.",
            category=Category.APPS,
            subcategory="Browsers",
            risk=Risk.MEDIUM,
            details=[
                *details,
                "Repository: https://pkg.helium.computer/deb, signed with the key "
                "from the developers' GitHub.",
                "Updates arrive through apt together with the rest of the system.",
            ],
            steps=[
                Install(["curl", "ca-certificates"], optional=True),
                Run(["install", "-d", "-m", "0755", "/etc/apt/keyrings"]),
                Run(["curl", "-fsSL", HELIUM_KEY_URL, "-o", HELIUM_KEY]),
                Run(["chmod", "0644", HELIUM_KEY]),
                WriteFile(HELIUM_LIST, _helium_list_content, "the Helium apt source"),
                Run(["apt-get", "update"]),
                Run(["apt-get", "install", "-y", "helium-bin"], timeout=1800.0),
            ],
            undo_steps=[
                Remove(["helium-bin"]),
                Run(["rm", "-f", HELIUM_LIST, HELIUM_KEY]),
                Run(["apt-get", "update"], allow_fail=True),
            ],
            detect=lambda probe, sys_: probe.has_package("helium-bin"),
        )
    return Task(
        id="apps-helium",
        title="Helium",
        summary="A privacy first Chromium, as the developers' AppImage.",
        category=Category.APPS,
        subcategory="Browsers",
        risk=Risk.MEDIUM,
        details=[
            *details,
            f"The newest release lands in ~/{HELIUM_APPIMAGE}; run it from there.",
            "Running an AppImage needs FUSE (the fuse2 package on most distributions).",
            "With Gear Lever installed (System tools), the file is handed over to it "
            "automatically: menu entry, managed updates.",
            "It does not update itself; rerun this task for a new version.",
        ],
        steps=[
            Install(["curl"], optional=True),
            Shell(_HELIUM_APPIMAGE_SCRIPT, root=False),
            _gearlever_integrate(HELIUM_APPIMAGE),
        ],
        undo_steps=_appimage_remove_steps("helium", HELIUM_APPIMAGE),
        detect=_appimage_detect("helium", HELIUM_APPIMAGE),
    )


def _gnome(system: System) -> bool:
    return "GNOME" in system.desktop.upper()


def _qt_desktop(system: System) -> bool:
    desktop = system.desktop.upper()
    return "KDE" in desktop or "LXQT" in desktop


def _plain_desktop(system: System) -> bool:
    """A desktop without its own tweak tool: Xfce, LXDE, a bare window manager."""
    desktop = system.desktop.upper()
    return "GNOME" not in desktop and "KDE" not in desktop


def _desktop_tool_tasks(system: System) -> list[Task]:
    """Tweak tools matched to the detected desktop, GNOME Tweaks style."""
    tasks = [
        Task(
            id="apps-gnome-tweaks",
            title="GNOME Tweaks",
            summary="The settings GNOME hides: fonts, window buttons, startup applications.",
            category=Category.APPS,
            subcategory="System tools",
            risk=Risk.SAFE,
            steps=[Install(["gnome-tweaks"])],
            undo_steps=[Remove(["gnome-tweaks"])],
            available=_gnome,
            detect=lambda probe, sys_: probe.has_package("gnome-tweaks"),
        ),
        Task(
            id="apps-extension-manager",
            title="Extension Manager",
            summary="Browses and installs GNOME Shell extensions without a web browser.",
            category=Category.APPS,
            subcategory="System tools",
            risk=Risk.SAFE,
            details=["Source: Flathub.", "Application id: com.mattjakeman.ExtensionManager"],
            steps=[_flatpak_install(["com.mattjakeman.ExtensionManager"])],
            undo_steps=[_flatpak_uninstall(["com.mattjakeman.ExtensionManager"])],
            available=_gnome,
            detect=lambda probe, sys_: probe.has_flatpak_app("com.mattjakeman.ExtensionManager"),
        ),
        Task(
            id="apps-dconf-editor",
            title="dconf Editor",
            summary="Raw access to every GNOME and GTK setting, including the undocumented ones.",
            category=Category.APPS,
            subcategory="System tools",
            risk=Risk.SAFE,
            details=["Changing keys blindly can misconfigure applications; it warns on write."],
            steps=[Install(["dconf-editor"])],
            undo_steps=[Remove(["dconf-editor"])],
            available=_gnome,
            detect=lambda probe, sys_: probe.has_package("dconf-editor"),
        ),
        Task(
            id="apps-lxappearance",
            title="LXAppearance",
            summary="GTK theme, icon and font switcher for desktops without one.",
            category=Category.APPS,
            subcategory="System tools",
            risk=Risk.SAFE,
            details=["The standard way to theme GTK applications under Xfce, LXDE or a bare WM."],
            steps=[Install(["lxappearance"])],
            undo_steps=[Remove(["lxappearance"])],
            available=_plain_desktop,
            detect=lambda probe, sys_: probe.has_package("lxappearance"),
        ),
    ]
    kvantum = by_family(
        system,
        rhel=["kvantum"],
        arch=["kvantum"],
        debian=["qt5-style-kvantum"],
        suse=["kvantum-qt5"],
    )
    if kvantum:
        tasks.append(
            Task(
                id="apps-kvantum",
                title="Kvantum",
                summary="A theme engine for Qt applications, with its own theme manager.",
                category=Category.APPS,
                subcategory="System tools",
                risk=Risk.SAFE,
                details=[
                    "Themes KDE, LXQt and other Qt applications beyond what System "
                    "Settings offers.",
                ],
                steps=[Install(kvantum)],
                undo_steps=[Remove(kvantum)],
                available=_qt_desktop,
                detect=(
                    lambda names: lambda probe, sys_: probe.has_any_package(*names)
                )(kvantum),
            )
        )
    if system.family != "arch":
        # On Arch nitrogen lives in the AUR, which the package manager
        # cannot reach on its own.
        tasks.append(
            Task(
                id="apps-nitrogen",
                title="Nitrogen",
                summary="A wallpaper setter for window managers without a desktop.",
                category=Category.APPS,
                subcategory="System tools",
                risk=Risk.SAFE,
                details=["X11 only; on Wayland the compositor sets the wallpaper."],
                steps=[Install(["nitrogen"])],
                undo_steps=[Remove(["nitrogen"])],
                available=_plain_desktop,
                detect=lambda probe, sys_: probe.has_package("nitrogen"),
            )
        )
    return tasks


# ------------------------------------------------------------- Maintenance


def _maintenance_tasks(system: System) -> list[Task]:
    pm = system.package_manager
    steps: list[Step] = []
    if pm and pm.autoremove:
        steps.append(Run([pm.binary, *pm.autoremove], allow_fail=True))
    if pm and pm.clean:
        steps.append(Run([pm.binary, *pm.clean], allow_fail=True))
    steps.append(Run(["journalctl", "--vacuum-size=500M"], allow_fail=True))
    steps.append(
        Run(["find", "/var/lib/systemd/coredump", "-type", "f", "-delete"], allow_fail=True)
    )

    return [
        Task(
            id="maint-cleanup",
            title="Cleanup: cache, orphaned packages, journal",
            summary="Frees disk space without touching user configuration.",
            category=Category.MAINTENANCE,
            risk=Risk.SAFE,
            details=[
                "Removes packages installed as dependencies that nothing needs any more.",
                "Clears downloaded packages and trims the systemd journal to 500 MiB.",
                "Deletes stored crash dumps from /var/lib/systemd/coredump.",
            ],
            steps=steps,
        ),
        Task(
            id="maint-flatpak",
            title="Flatpak maintenance: update, unused runtimes, repair",
            summary="Updates every Flatpak, drops what nothing uses and verifies the store.",
            category=Category.MAINTENANCE,
            risk=Risk.SAFE,
            details=[
                "flatpak update brings every application and runtime up to date.",
                "flatpak uninstall --unused removes runtimes no application needs any more.",
                "flatpak repair checks the local store for damage; on a large "
                "installation it can take a few minutes.",
            ],
            steps=[
                Run(
                    ["flatpak", "update", "-y", "--noninteractive"],
                    allow_fail=True,
                    timeout=3600.0,
                ),
                Run(
                    ["flatpak", "uninstall", "--system", "--unused", "-y", "--noninteractive"],
                    allow_fail=True,
                ),
                Run(["flatpak", "repair", "--system"], allow_fail=True, timeout=3600.0),
            ],
            available=lambda sys_: sys_.has("flatpak"),
        ),
        Task(
            id="maint-thumbnails",
            title="Thumbnail cache",
            summary="Clears the file manager thumbnail cache in ~/.cache/thumbnails.",
            category=Category.MAINTENANCE,
            risk=Risk.SAFE,
            details=[
                "Thumbnails are rebuilt on demand the next time a directory is opened.",
                "After years of use this cache commonly holds hundreds of megabytes.",
            ],
            steps=[Shell("rm -rf ~/.cache/thumbnails/*", root=False, allow_fail=True)],
        ),
    ]


def build(system: System) -> list[Task]:
    return [
        *_flatpak_tasks(system),
        *_snap_tasks(system),
        *_tweak_tasks(system),
        *_gaming_tasks(system),
        *_shell_tasks(system),
        *_app_tasks(system),
        *_maintenance_tasks(system),
    ]
