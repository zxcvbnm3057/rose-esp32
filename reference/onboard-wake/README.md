# Onboard wake-word reference

This directory archives the previous ESP-SR implementation and model packing script. PlatformIO does not compile or upload these files. `wake_word.c` is a snapshot of the audio worker before model removal. `idf_component.yml.example` records the former ESP-SR version.

On a future target, check that the model fits available memory and that inference can keep up with the I²S sample clock before restoring the detector. The current firmware keeps the existing audio protocol and sends raw 16 kHz, signed 16-bit mono PCM through the dedicated audio connection.
