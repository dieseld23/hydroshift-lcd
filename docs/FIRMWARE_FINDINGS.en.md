# Additional firmware findings (static analysis, December 2026)

These notes add to [FIRMWARE_NOTES](FIRMWARE_NOTES.en.md). They come from a byte-level
comparison of the official images for pid 7398 (0.6, 0.7, 1.2, 1.3) and of two pid 739A images
(V3.0B.02E and V3.0C.013): every function compared after masking addresses, the read-only data,
and the compressed initialised data after unpacking it.

**Nothing here was tested on hardware.** Addresses are file offsets, as in FIRMWARE_NOTES.

## 1. The display timing differs between the clean and the wave versions

The LCD controller is set up once at start-up by one routine (`0x294B4` in 0.6/0.7/1.2,
`0x296DC` in 1.3). The routine's code is the same in all four versions. Its values are not:

| LCD controller setting | 0.6 and 0.7 (no wave) | 1.2 and 1.3 (wave) |
|---|---|---|
| Pixel clock target | 30,000,000 | 26,000,000 |
| Horizontal: sync / back porch / front porch | 10 / 46 / 210 | 10 / 46 / 80 |
| Vertical: sync / back porch / front porch (lines) | 10 / 23 / 22 | 2 / 12 / 22 |
| Pixels per line × lines per frame | 746 × 535 | 616 × 516 |
| Refresh at the target clock | about 75 Hz | about 82 Hz |
| Vertical sync to first visible line | about 0.82 ms | about 0.33 ms |

Where the values are:

| | 0.6 | 0.7 | 1.2 | 1.3 |
|---|---|---|---|---|
| Clock target (u32, literal pool) | `0x296A8` | `0x296A8` | `0x296A8` | `0x298D0` |
| Horizontal (3 × u16) | `0x939C0` | `0x93E2C` | `0x943A8` | `0x94708` |
| Vertical (3 × u8) | `0x939C8` | `0x93E34` | `0x943B0` | `0x94710` |

- The routine divides the clock source by the target and writes the divider to `0xB0000210`
  bits 8–15. The source frequency is read from `0xB0000224` at run time (12 MHz reference), so
  the real pixel clocks are not known from the image alone.
- Horizontal goes to `0xB1002010` as `sync<<24 | back<<12 | front`; vertical to `0xB1002014` as
  `sync<<16 | back<<8 | front`. Resolution (480 × 480) is unchanged.
- This routine is the only caller of the two timing writers.
- The pid 739A images carry the same values as the 7398 images of the same generation.

**Why this is a candidate for the static-image wave.** The wave shows on the built-in logo,
with zero host traffic and with any content, and it follows the firmware version. A change in
the controller's timing would do all of that. FIRMWARE_NOTES already names the unlocked VSYNC
half-buffer toggle as a race suspect; with the new values the time between vertical sync and
the first visible line is less than half of what it was, so that race has less room.

**It is not proven.** The real clock and the panel's limits are unknown. The direct test would
be a 1.3 image that differs from the official one only in these values. As far as we know
nobody has flashed one.

## 2. Everything else that differs between 0.7 and 1.2

- About 45 changed blocks of code, almost all between `0x77000` and `0x83000`: the third HID
  report (the 512-byte channel), the `0x8E` command, and the host-silence timer below.
- Read-only data: the dispatch tables and the timing values above. Nothing else.
- Initialised data (stored compressed, see §6): the HID report descriptor gains report 3, and
  the version strings change. Nothing else.
- From 1.2 to 1.3 the timing values do not change.

## 3. Handshake `0x81`: the temperature bytes are fixed zeros

The reply handler (`0x79B4C` / `0x79D08` / `0x7A088` / `0x7A318` for 0.6 / 0.7 / 1.2 / 1.3) is
byte-for-byte identical in every image, including pid 739A. It has no calls and no branches.

- Payload bytes 4–6 (valid, temp_int, temp_frac) are written from a constant 0. There is no
  sensor read behind them, so "the temp sensor reads 0" holds for every unit, not only the
  tested one. None of the pid 7398 images contains a `temp`, `therm`, `celsi` or `coolant`
  string.
- Fan and pump RPM are measured: two routines (1.3 `0x3C79C` and `0x3C800`) time the gap between
  tach pulses and compute `10000 / (2 × gap) × 60`. The division comes first, so RPM is reported
  in steps of 60.
- The handler also writes two bytes outside the declared 7-byte payload: buffer offset `0x0D`
  holds bit 9 of the word at `0x8039A000`, and offset `0x3F` holds the byte at `0x8039A010`.
  Clients that trim the reply to the declared length never see them.

## 4. The 1.2 "event scheme": a host-silence timer and what `0x8E` really does

- Bit `0x100` of the word at `0x8039A000` is set by the USB receive routine (0.7 `0x4E070`,
  1.2 `0x4E0BC`, 1.3 `0x4E314`) on the first packet from the host, on any report. Every packet
  refreshes a "last packet" time. USB set-up routines clear the bit (1.3: `0x7A4D4`, `0x7A60C`,
  `0x81A08`, `0x82004`). This code is the same in 0.7.
- The USB task tests that bit every pass (0.7 `0x81640`, 1.2 `0x81B14`, 1.3 `0x81E5C`). If the
  host has been silent for a threshold, 0.7 (5000 ticks) only restarts the timer. 1.2 and 1.3
  (20000 ticks) raise pending flag `0x80`, set the state byte at `0x8039C840 + 0xA` to 2, and
  repeat every 20000 ticks while the host stays silent.
- Pending flag `0x80` is slot 7 of the report-1 reply table, which is command `0x8E`. Its reply
  routine (1.3 `0x77D60`) copies the state byte into payload byte 0 and sets the byte to 3. So
  after a silence the device sends an unprompted `0x8E` report with payload 2.
- The receive handler for `0x8E` (1.3 `0x79960`) only sets the state byte to 1 and raises the
  same flag. That is where the documented "payload 1 = ok" comes from. We did not find a reset
  action in that handler; whether another routine acts on the state byte was not traced.
- The timer cannot expire while a host polls once a second, and it cannot start if no host has
  sent a packet since USB came up. It is therefore an unlikely cause of the continuous wave.

## 5. Receive dispatch

In 1.3 the receive routine dispatches report 1 through the table at `0x85DBC` (commands
`0x81`–`0x8E`), report 2 through `0x85DF8` (`0x0A`–`0x17`), and report 3 with command `0x0D`
through the single entry at `0x85E34`. The 0.7 routine has no report-3 branch; 1.2 added it.

The routine FIRMWARE_NOTES lists as the media task (`0x3C178` in 0.7, `0x3C3A0` in 1.3) reads to
us as the reply dispatcher: it walks the pending flags for reports 1, 2 and 3 and calls the
reply handlers. The loop that calls it starts at `0x81DB0` in 1.3.

In the LCD-control path (1.3 `0x3C69C`), the byte at packet offset `0x12` (the fps byte) is
divided into 1000 when it is 30 or less: a frame interval in milliseconds.

## 6. Image packing and integrity

- The initialised-data section is stored compressed (the ARM toolchain's LZ77 scheme) and
  unpacked at start-up. The region table is found through the two words at `0xEC`: one entry
  copies the packed data upward, one unpacks it back, one clears the zero-initialised area.
- None of the pid 7398 images contains CRC-32, CRC-16, Adler, MD5 or SHA constants. That agrees with
  FIRMWARE_NOTES: the application checks the magic and a byte-for-byte copy, nothing more. The
  bootloader is not part of these files and was not examined.

## Not checked

- The length of one clock tick. The RPM formula gives sensible values only if a tick is 0.1 ms.
- The real pixel clock, and the panel's timing limits.
- Most of the changed USB and media code beyond the paths described here.
- A small region of Thumb library code was compared as raw bytes only.
