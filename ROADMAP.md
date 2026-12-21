# What's next for the Exynos 8895 mainline kernel

The things still missing or incomplete, roughly in the order I'd do them.
"Effort" is a guess: **S** = an evening, **M** = a day or two, **L** = many
days, **XL** = a project of its own. See the [README](README.md) for what
already works.

## Daily use

| # | Item | Why it matters | Effort | Notes |
|---|---|---|---|---|
| 1 | ~~Display brightness and screen off~~ | **Done.** Brightness through the panel's AOR on the bootloader's gamma; the panel sleeps when the screen is off. | — | Follow-up: calibrated gamma curves (vendor computes them from the panel's MTP) for the full brightness range. |
| 2 | ~~Charger driver (MAX77865)~~ | **Done.** Charger type detection, 0.5 / 1.5 / 2.1 A, QC 2.0 at 9 V (2.5 A), USB PD / Type-C current (untested), battery temperature limits, charger watchdog. | — | Follow-ups: QC 2.0 9 V done; USB PD and Type-C current in but untested with a PD charger; Samsung AFC (serial protocol on D-, through the MUIC), interrupts instead of the 5 s poll, keeping the charger watchdog fed during suspend. |
| 3 | ~~Vibration motor~~ | **Done** (homecharlygit's `max77865-pmic`, from the ztOS S8+ port): the MAX77865 haptic block on SoC PWM1, a force-feedback input device. | — | |
| 4 | ~~Notification LED~~ | **Done** (same driver): the MAX77865 RGB LED, `red/green/blue:status`. | — | |
| 5 | ~~Bluetooth (BCM4361)~~ | **Done.** `hci_bcm` on UART1 with the vendor `.hcd` patch, real address from EFS; A2DP headphones work. | — | Follow-ups: a waybar/GUI for pairing, runtime PM through the wake GPIOs. |
| 6 | ~~Power off~~ | **Done.** `poweroff` works; a charger plugged into the powered-off phone starts off-mode charging (battery screen, hold power to boot). | — | Follow-up: put the panel to sleep in off-mode charging instead of showing black (needs exynosdrm in the initramfs). |
| 7 | **Suspend**: ~~s2idle~~, deep sleep | The big one for battery life. | L–XL | **s2idle works** (power key and RTC alarm wake it; USB, UFS, display, charger survive; 20+ cycles tested). Deep sleep (SoC SLEEP through the APM, vendor `exynos-pm` / pwrcal: PMU system power tables, wakeup masks, pad retention, PSCI index 133) is next; also waking on a charger/USB plug (MUIC/S2MM005 interrupts as wakeup sources). |

## Speed and power

| # | Item | Why it matters | Effort | Notes |
|---|---|---|---|---|
| 8 | ~~microSD above 7 MHz~~, UHS | **High speed done** (41.6 MHz, ~18 MB/s reads): the cause was the extended TMOUT layout. | M | Next: UHS-I SDR50/SDR104 (1.8 V switch through LDO2, tuning, a 200 MHz card clock: the vendor uses an 800 MHz parent), for 50+ MB/s. Exactly 50 MHz in high-speed mode also needs a 200 MHz `ciu` clock (now 166.6 MHz from SHARED4). |
| 9 | **Power domains (G3D first)** | GPU and other blocks stay powered even when idle. | M | G3D PMU config 0x164840e0 / status 0x164840e4; vendor also turns PLL_G3D on in CMU_G3D. Mainline `exynos-pm-domains` may work with a new compatible. |
| 10 | ~~Hardware video decode (MFC)~~ | **Done** (H.264, HEVC, VP8, VP9 via V4L2; Firefox H.264/HEVC with the patched libavcodec). | — | Follow-ups: VP9 in Firefox (its bundled decoder has no V4L2), the encoder (untested). |
| 11 | **GPU AFBC warning** | Mesa prints "Tile size is smaller than AFBC superblock"; harmless so far. | S | Check Mesa's panfrost AFBC handling for G71 / disable AFBC for scanout. |

## Bigger hardware

| # | Item | Why it matters | Effort | Notes |
|---|---|---|---|---|
| 12 | ~~USB host / OTG~~, USB 3 | **Host mode done** (S2MM005 Type-C driver, VBUS from the charger). | M–L | USB 3: the PHY now sets up the SuperSpeed part (vendor tuning, CR-port writes) and picks the port for the plug orientation from gpi1-7 as the vendor does; **untested at 5 Gbps** (only USB 2 cables so far). gpi1-7 didn't change when the plug was flipped with a USB 2 cable: check with a USB 3 cable, both ways round. |
| 13 | **Audio** | Speaker, earpiece, mics. | L | **Headphone and loudspeaker playback work** (ABOX + Calliope firmware, CS47L93 with FLL1 from MCLK1 = XCLKOUT 26 MHz). Loudspeaker: MAX98506 on UAIF4, pins gph3-0..3 (the vendor DT names the wrong ones), picked with the `Output` control: see [notes/loudspeaker.md](notes/loudspeaker.md). **Earpiece, the two mics (capture through WDMA1) and jack detection work** (the MICD clamp on JD1 + JD2, the output follows the jack). Next: the headset mic and buttons (untested), the ABOX ASRC for 44.1 kHz, suspend with a stream open (refused for now). ABOX system suspend works (ported from Saihaj Johal's S8 work: power down before sleep, firmware booted again on resume, power cycle after an aborted suspend). |
| 14 | ~~**Sensors**~~ (accelerometer, gyro, magnetometer, barometer, light, proximity) | **Done** (BCM4773 hub driver + Samsung's `lhd` in a chroot; [notes](notes/sensors.md)). | — | Follow-ups: an own patch loader instead of `lhd`, magnetometer calibration, the patch and chroot in the TWRP zip installer, GNSS. |
| 15 | **NFC** | Low value on Linux. | M | Samsung S3NRN82; mainline `s3fwrn5` might cover it. |
| 16 | **Modem**: ~~boot, LTE data, SMS~~, calls | Phone functions. | L–XL | **CP boots, LTE data on `rmnet0` works** ([notes](notes/modem.md)), AT commands work. **ModemManager** drives it through an own plugin (registration, data, texts, airplane mode, outgoing calls); **call audio** (downlink, earpiece) works on the `wip-call-audio` kernel branch. The CP is booted by own code (no Samsung `cbd` any more). Next: call audio into real code, uplink and incoming calls, a dialer, RFS file serving. |
| 17 | **Cameras**: ~~front~~, ~~rear~~; fingerprint, iris | Photos, video calls. | XL | **Front camera works** (S5K3H1 raw through CSIS1 + DMA, libcamera software ISP; [notes](notes/camera.md)). **Rear camera works** (S5K2L2 through the 73C3 companion, 2016x1512 at 30 fps); contrast autofocus for both (libcamera patch), rear OIS started with the stream. Full resolution 4032x3024. Next: image quality (colour, exposure) vs the vendor ISP, verifying OIS, front EEPROM calibration. Fingerprint and iris are secure-world only. |
| 19 | **DisplayPort over USB-C** (DP alt mode) | An external monitor, desktop use (Samsung's DeX uses it). | L–XL | Not started; waiting for a USB-C to DisplayPort cable (UGREEN CM556), test screen a Samsung Odyssey G5 (1440p, DP in). Pieces, from the vendor 4.4 kernel: (1) the **S2MM005's firmware** does the alt mode negotiation itself, the host reads the pin assignment and HPD from its registers (vendor `drivers/ccic/ccic_alternate.c`): add a Type-C altmode to our `s2mm005` driver; (2) the **USB3/DP combo PHY** switches lanes to DP (DP PHY isolation at PMU 0x72C), next to the orientation handling we already have; (3) the **DP controller** at 0x11090000 (IRQ 340): a new DRM bridge driver (vendor `displayport_drv.c` / `_reg.c` / `_edid.c`, ~6000 lines; mainline's analogix DP is a different IP): AUX, EDID, link training, SST video; (4) **DECON-T** (0x12A40000, vendor decon2) as a second CRTC feeding it. Audio over DP (its ADMA) later. First step: check the cable mirrors on Samsung's kernel (Android or ARMtix 4.4, `backup/sda7-armtix-k37.img`), then dump the S2MM005, PHY, DP and DECON-T registers there as the reference. A plain cable (pin assignment C, four DP lanes) first; DP and USB 3 at once (pin assignment D) after. |

## Other phones

| # | Item | Why it matters | Effort | Notes |
|---|---|---|---|---|
| 18 | **S8 and Note 8**: ~~one boot image~~, testing | The same kernel for the whole S8 series. | M | **One boot image for all three**: DTs for the S8 (`dreamlte`) and Note 8 (`greatlte`), the shim picks one by S-Boot's version string and passes S-Boot's RAM banks, the DTBH accepts every board revision. **Untested on the Note 8** (no such phone here); on the S8, Saihaj Johal tested the S6SY761 touchscreen fixes and the rear camera rotation (his S8 port). Next: reports from owners; the Note 8's S Pen (Wacom W90xx on I2C) and rear dual camera; the zip's firmware copy by each phone's file names. |

## Known glitches

- **"CPU1 failed to come online"**: seen once in about 16 boots; not reproduced since.
- **WiFi**: hotspot / P2P and power saving not tried. Wi-Fi 7 routers crashed the firmware on association (its BSS max idle support); patch 0033 turns that off.
- **Suspend**: once in 20 resumes, the first fuel gauge / battery thermistor read timed out (-110). The rear camera's focus motor (`ak7375`) fails to resume (I2C -110) and its clock is then disabled twice (a WARN).
- **Display**: no plane blend-mode property; full power-up from off is missing, which suspend will need.

## Housekeeping

- Run checkpatch on all patches and write dt-binding docs, before any of this goes upstream.
- Remove the dev-loop leftovers from the phone at the end: the autorecovery flag and `/root/mainline/init-wrapper`.
- The original 4.4 kernel is backed up at `backup/sda7-armtix-k37.img` if you want to go back.

## Suggested order

s2idle works; deep sleep (7) is the biggest battery win left.
