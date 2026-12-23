"""PlatformIO post-build step: copy each build into the hub's firmware store.

After `firmware.bin` is built, this copies the bootloader, partition table,
boot_app0 and app images (with their flash offsets) to
hub/firmware/<env>/ and writes a manifest.json. The hub's setup station
flashes devices from there, so building in PlatformIO is all it takes to
publish new firmware to the hub.

Each part is written at its own offset when flashing, so the NVS partition
(pager number, frequency) survives a firmware update.
"""
import datetime
import hashlib
import json
import os
import shutil

Import("env")  # noqa: F821  (provided by PlatformIO/SCons)

ROLES = {"pager": "pager", "repeater": "repeater", "modem": "modem"}


def _define(name, default=None):
    """Value of -D name=value from the env's CPPDEFINES."""
    for d in env.get("CPPDEFINES", []):  # noqa: F821
        if isinstance(d, (list, tuple)) and len(d) == 2 and d[0] == name:
            return str(env.subst(str(d[1])))  # noqa: F821
        if d == name:
            return "1"
    return default


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def export(source, target, env):
    env_name = env["PIOENV"]
    role = ROLES.get(env_name.split("_")[0])
    if not role:
        return
    project_dir = env.subst("$PROJECT_DIR")
    out_dir = os.path.join(project_dir, "hub", "firmware", env_name)
    os.makedirs(out_dir, exist_ok=True)

    images = [(off, env.subst(path)) for off, path in env.get("FLASH_EXTRA_IMAGES", [])]
    images.append((env.subst("$ESP32_APP_OFFSET") or "0x10000", str(target[0].get_abspath())))

    parts = []
    for offset, path in images:
        if not os.path.isfile(path):
            print(f"[PageForce] firmware store: missing {path}, not exported")
            return
        name = os.path.basename(path)
        if name.startswith("bootloader"):
            name = "bootloader.bin"
        shutil.copyfile(path, os.path.join(out_dir, name))
        parts.append({"offset": offset, "file": name, "size": os.path.getsize(path),
                      "sha256": _sha256(path)})

    board = env.BoardConfig()
    board_name = (_define("PF_BOARD_NAME") or env_name).strip('\\"')
    manifest = {
        "env": env_name,
        "role": role,
        "board": board_name,
        "board_id": env.subst("$BOARD"),
        "fw_version": int(_define("PF_FW_VERSION", "0")),
        "chip": board.get("build.mcu", "esp32s3"),
        "flash_size": board.get("upload.flash_size", "detect"),
        "use_1200bps_touch": bool(board.get("upload.use_1200bps_touch", False)),
        "built": datetime.datetime.now().isoformat(timespec="seconds"),
        "parts": parts,
    }
    with open(os.path.join(out_dir, "manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
    print(f"[PageForce] firmware store: {env_name} v{manifest['fw_version']} -> hub/firmware/{env_name}/")


env.AddPostAction("$BUILD_DIR/${PROGNAME}.bin", export)  # noqa: F821
