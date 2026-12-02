# Nikon Z5 Data Acquisition (f/16)

## Requirements

- A DSLR camera(Canon or Nikon) connected via USB, with a lens supporting f/16
- Python 3, Pillow, gphoto2, and ExifTool

## Usage

1. Set the camera to photo mode, P mode, AF-S, single-point AF, and single-frame release. Disable Auto ISO and flash.
2. Open a terminal in this directory and run:

   ```bash
   bash run_capture.sh
   ```

3. At STEP 1, press Enter to autofocus and capture the reference images.
4. Wait for `P-mode session closed` and STEP 2. Switch to M mode without changing focus, then press Enter to start acquisition.

Optional commands:

```bash
bash run_capture.sh static 10
bash run_capture.sh static 1000 --max-captures 3
bash run_capture.sh --help
```

The default scene category is `static` and the illumination label is `1000`.

## Capture Settings

- Aperture: f/16
- Shutter speed: 1/4000, 1/2000, 1/1000, 1/500, 1/250, 1/125, 1/60, 1/30, 1/15, 1/8, 1/4, 1/2 s
- ISO: 100, 200, 400, 800, 1600, 3200, 6400

Up to 84 manual exposure settings are captured, subject to exposure and brightness filtering. Camera settings are verified by readback and EXIF.

## Output

JPEG and NEF images, metadata, capture plans, and logs are saved in `captures/` by default. Images are downloaded to the computer; SD card backup is not guaranteed.

**Note:** This version has been syntax-checked and mock-tested, but has not yet been validated on a physical camera.
