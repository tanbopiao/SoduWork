'use strict';

// Match fs.Stats.mtimeMs, which converts the POSIX seconds and nanoseconds
// separately. Converting the full epoch nanoseconds to Number first loses bits.
function mtimeMs(stat) {
  const nsPerSecond = 1_000_000_000n;
  let seconds = stat.mtimeNs / nsPerSecond;
  let nanos = stat.mtimeNs % nsPerSecond;
  if (nanos < 0n) {
    seconds -= 1n;
    nanos += nsPerSecond;
  }
  return Number(seconds) * 1000 + Number(nanos) / 1e6;
}

module.exports = { mtimeMs };
