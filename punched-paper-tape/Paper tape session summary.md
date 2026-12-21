# Paper tape recovery – session summary

*13 December 2026*

## Goal

Read an old 7-level punched paper tape (about 20 m long, 7 data holes plus a sprocket row) using a camera, and turn it into text.

## Rig

- **Computer:** MacBook Air M2, macOS Sequoia
- **Camera:** iPhone 14 Pro as Continuity Camera, pointing down at the tape. Turn off Center Stage and the other video effects.
- **Light:** a backlit window under the tape, so the holes show up as bright dots
- **Transport:** the camera stays fixed and the tape is pulled through by hand, with no tension on the roll

## The tool: `tapereader.py`

A Python/OpenCV program that reads the tape from the live camera:

- You drag a box over the lit tape and press **c** to calibrate on a stretch with plenty of holes. The calibration is saved for later runs.
- It measures how far the tape moves between frames, locks onto the sprocket holes, and reads the 7 data channels at each column. Each column is read in many frames and the readings are combined, with the most weight given to readings from the middle of the view.
- A pace bar shows characters per second (green = good, yellow = limit, red = too fast) and beeps when you go too fast. Decoded text scrolls live at the bottom of the window.
- It tries both bit orders and both reading directions, and picks the one that gives the most plausible text.
- Results are saved every 5 s and on exit (also on Ctrl-C) as `<name>.txt` (text) and `<name>.jsonl` (raw readings per column).
- `python3 tapereader.py decode <name>.jsonl` decodes saved readings again.

Setup and use:

```
pip3 install opencv-python numpy
python3 tapereader.py --list-cameras
python3 tapereader.py --camera 0 --out mytape
```

Click once on the camera window so it receives the keys. **space** pauses, **q** or **Esc** quits, **r** draws a new box.

## Runs and results

| Run | Result |
|---|---|
| Test clip | Decoded the beginning of the program correctly |
| Run 1 | About two-thirds clean; about 3.4 m unreadable because the tape slid sideways out of the light |
| Run 2 (whole tape, after the fixes) | Nearly perfect, with 3 single-character misreads |
| Run 1 and Run 2 combined | **Complete: 332 lines, nothing missing** |

## What's on the tape

7-bit ASCII. Danish Pascal source code for computing the frequency response (amplitude and phase) of cascaded digital filter sections. Before the code is a leader with the label punched as hole lettering.

1. Shared declarations (`CONST`, `TYPE`, `VAR`), most likely the include file `[HZVAR`
2. `PROGRAM HAFZ`, the main program, which writes the files `HZAMPL` and `HZFASE`
3. `HZSUB` with `REKPOL`, `POLREK`, `ADDREK`, `MULTPOL`
4. `HZSUB` with `IN_FRA_FIL`, which reads coefficients from a file
5. `HZSUB` with `INKOEFTAST` (keyboard input of coefficients) and `INPARM` (frequency range and options)

Notes on the text:

- Q stands for Ø throughout (`QNSKES` = ØNSKES, `OVERFQRINGSFUNKTIONEN`), and AE/AA for Æ/Å. This is how the tape was punched, not a misread.
- **Check by hand:** the dashed line under `H[LED](Z)=` read as 37 dashes in one run and 39 in the other. The formula lines around it are 38 wide, so 38 is probably correct. The file has 37.
- Lines that look like bugs in the original code (both runs agree on them):
  - `MULTPOL` multiplies the angles; it should add them.
  - The phase wrap-around steps by `PI`; it should step by `2*PI`.
  - `NAEVNGRD[COUNTL]:=COUNTN-NAEVNIND[COUNTN]-1` most likely should use `NAEVNIND[COUNTL]`.

## Problems found and fixed along the way

| Problem | Cause | Fix |
|---|---|---|
| Keys didn't reach the program | The OpenCV window needs a click before it gets the keyboard on macOS | Startup hint, Esc also quits, Ctrl-C now stops and saves |
| Results lost on Ctrl-C | Program was killed without saving | Saves every 5 s and on exit |
| Calibrated on the wrong row of holes | Stains and a light leak along the tape edge | Only round, hole-sized blobs used; checks that the sprocket spacing is regular |
| Junk in Run 1 | Tape edge slid out of the lit window | Red "TAPE OUT OF THE LIGHT" warning and beep; affected stretches marked `[...]` instead of filled with junk |
| Risk of locking onto a wrong row | Tracking followed whatever was bright near the last position | Sprocket row found again in every frame, told apart from data holes by their smaller height |
| Characters lost in runs of the same character | A repeating pattern lets the motion measurement slip a whole column | Motion must agree with the speed just before; a 50-character run now counts exactly |
| Wrong decoding choice on short runs | The punched label lettering dominated the scoring | Scoring based on the best-looking stretch of text, plus a list of common words and Pascal keywords |

## Tips for future tapes

- Use a guide only slightly wider than the tape, or a lit window a bit taller than the tape, so the tape can't drift out of the light.
- Keep the pace in the green zone (about 13 characters/s at 30 fps).
- Calibrate on a stretch with plenty of holes, not on the label or a stained part.
- If a stretch fails, pull the tape back a little and carry on; the program joins the pieces. A second full run can be merged with the first to fix single misreads.

## Files

- `tapereader.py`: the reader (latest version)
- `HZ Pascal programs.txt`: the complete recovered text
- `mytape recovered.txt`: Run 1 with its unreadable stretches marked
- `test clip decoded.txt`: decoding of the first test clip
