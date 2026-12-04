"""Build and upload the ESP-SR model image with the PlatformIO firmware."""
import csv
import os
from pathlib import Path
import subprocess
import tempfile

Import("env")

project = Path(env.subst("$PROJECT_DIR"))
build = Path(env.subst("$BUILD_DIR"))
component = project / "managed_components" / "espressif__esp-sr"
sdkconfig = project / f"sdkconfig.{env.subst('$PIOENV')}"
partition_table = project / env.BoardConfig().get("build.partitions")
model_name = env.GetProjectOption("custom_wake_model")
if env.BoardConfig().get("build.mcu") == "esp32c6" and not model_name.startswith("wn9s_"):
    raise RuntimeError("Rose ESP32-C6 requires a low-memory WakeNet9s (wn9s_*) model")
with partition_table.open() as table:
    _, _, _, address, size, *_ = next(
        row for row in csv.reader(table, skipinitialspace=True) if row and row[0] == "model"
    )


def pack_model(target, source, env):
    packer = component / "model" / "movemodel.py"
    # Select the PlatformIO model explicitly for the packaging step.
    settings = '\n'.join(line for line in sdkconfig.read_text(encoding="utf-8").splitlines()
                         if not line.startswith(("CONFIG_SR_WN_", "CONFIG_ESP_SR_EXTERNAL_MODEL_PATH=")))
    settings += f"\nCONFIG_SR_WN_{model_name.upper()}=y\n"
    with tempfile.TemporaryDirectory() as directory:
        config = Path(directory) / "sdkconfig"
        config.write_text(settings, encoding="utf-8")
        subprocess.run(
            [env.subst("$PYTHONEXE"), str(packer), "-d1", str(config), "-d2", str(component), "-d3", str(build)],
            check=True,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )
    image = Path(str(target[0]))
    with image.open("rb") as stream:
        count = int.from_bytes(stream.read(4), "little")
        packed_name = stream.read(32).rstrip(b"\0").decode("ascii")
    if count != 1 or packed_name != model_name or image.stat().st_size > int(size, 0):
        raise RuntimeError(f"Expected one {model_name} model that fits the model partition")


model = env.Command(
    str(build / "srmodels" / "srmodels.bin"),
    [str(sdkconfig), str(partition_table), str(project / "dependencies.lock"),
     str(project / "platformio.ini"), str(project / "scripts" / "wake_model.py")],
    env.VerboseAction(pack_model, "Packing WakeNet model"),
)
env.Depends(str(build / "firmware.bin"), model)
env.Append(FLASH_EXTRA_IMAGES=[(address, str(build / "srmodels" / "srmodels.bin"))])
