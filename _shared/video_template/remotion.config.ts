import {Config} from '@remotion/cli/config';

// Fast, deterministic defaults for a headless runner.
Config.setVideoImageFormat('jpeg');
Config.setJpegQuality(82);
Config.setOverwriteOutput(true);
Config.setConcurrency(4);
Config.setX264Preset('veryfast');
Config.setChromiumOpenGlRenderer('swangle');

// Reuse the runner's system Chrome instead of downloading a second browser.
const chrome = process.env.CHROME_BIN;
if (chrome && chrome.trim().length > 0) {
  Config.setBrowserExecutable(chrome.trim());
}
