import { mkdirSync, rmSync, writeFileSync } from "node:fs";
import path from "node:path";

import type { Page } from "@playwright/test";

/** The size of the page, and of each frame: a laptop screen, with the desktop layout. */
export const SCREEN = { width: 1280, height: 800 };

/** The JPEG quality of each frame, 0 to 100: high, so that the text stays sharp. */
const QUALITY = 90;

/**
 * At most this many frames (Power of Ten rule 3: a fixed limit). Chromium sends
 * a frame only when the page changes, so a recording of a minute has a few
 * hundred, and this is far more than any recording needs.
 */
const MAX_FRAMES = 20_000;

/** How long the last frame stays on screen, in seconds, before the GIF starts again. */
const LAST_FRAME_SECONDS = 2;

interface Frame {
  /** The JPEG file, relative to the recording's folder. */
  file: string;
  /** When Chromium painted it, in milliseconds since 1970, like Date.now(). */
  time: number;
}

/** A stretch of the recording that plays faster than it happened. */
interface FastPart {
  start: number;
  end: number;
  speed: number;
}

/**
 * Records a page as a series of frames, with the time of each, using
 * Playwright's screencast: Chromium sends a JPEG of the page every time the
 * page changes. `stop()` writes `frames.txt`, which tells ffmpeg how long each
 * frame stays on screen (scripts/record-demo.sh turns it into a GIF and a video).
 *
 * Frames rather than a video file: they keep the text sharp, and a page that
 * doesn't change costs no frames at all.
 */
export class Recording {
  readonly #dir: string;
  readonly #frames: Frame[] = [];
  #fast: FastPart = { start: 0, end: 0, speed: 1 };
  /** Frames that came after MAX_FRAMES, and were dropped. */
  #dropped = 0;

  private constructor(dir: string) {
    this.#dir = dir;
  }

  /** Start recording `page` into `dir`, replacing the frames of an earlier recording. */
  static async start(page: Page, dir: string): Promise<Recording> {
    rmSync(path.join(dir, "frames"), { recursive: true, force: true });
    mkdirSync(path.join(dir, "frames"), { recursive: true });
    const recording = new Recording(dir);
    await page.screencast.start({
      size: SCREEN,
      quality: QUALITY,
      onFrame: ({ data, timestamp }) => {
        recording.#keep(data, timestamp);
      },
    });
    return recording;
  }

  #keep(data: Buffer, time: number): void {
    if (this.#frames.length >= MAX_FRAMES) {
      this.#dropped += 1; // stop() reports it: an error thrown here would get lost
      return;
    }
    const file = `frames/${String(this.#frames.length).padStart(5, "0")}.jpg`;
    writeFileSync(path.join(this.#dir, file), data);
    this.#frames.push({ file, time });
  }

  /** Play the time from `start` to `end` (both from Date.now()) `speed` times faster. */
  speedUp(start: number, end: number, speed: number): void {
    if (!(start <= end && speed >= 1)) {
      throw new Error(`Can't play ${String(start)} to ${String(end)} at ${String(speed)}x.`);
    }
    this.#fast = { start, end, speed };
  }

  /** Stop recording, and write frames.txt for ffmpeg. */
  async stop(page: Page): Promise<void> {
    await page.screencast.stop();
    if (this.#frames.length === 0 || this.#dropped > 0) {
      throw new Error(
        `The recording has ${String(this.#frames.length + this.#dropped)} frames, ` +
          `and must have 1 to ${String(MAX_FRAMES)}.`,
      );
    }
    writeFileSync(path.join(this.#dir, "frames.txt"), this.#concatList());
  }

  /**
   * The list for ffmpeg's concat demuxer: every frame, and how long it stays
   * on screen, which is until the next frame came.
   */
  #concatList(): string {
    const lines = ["ffconcat version 1.0"];
    for (const [index, frame] of this.#frames.entries()) {
      const next = this.#frames[index + 1];
      const seconds =
        next === undefined ? LAST_FRAME_SECONDS : this.#playTime(frame.time, next.time) / 1000;
      lines.push(`file '${frame.file}'`, `duration ${seconds.toFixed(3)}`);
    }
    // The demuxer ignores the last duration unless the last file comes again.
    lines.push(`file '${this.#frames.at(-1)?.file ?? ""}'`);
    return `${lines.join("\n")}\n`;
  }

  /** How long the time from `from` to `to` lasts in the recording, in milliseconds. */
  #playTime(from: number, to: number): number {
    const { start, end, speed } = this.#fast;
    const overlap = Math.max(0, Math.min(to, end) - Math.max(from, start));
    return to - from - overlap + overlap / speed;
  }
}
