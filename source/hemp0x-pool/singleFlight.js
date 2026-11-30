function singleFlight(task) {
  let running = false;
  return async function (...args) {
    if (running) return;
    running = true;
    try {
      return await task.apply(this, args);
    } finally {
      running = false;
    }
  };
}

module.exports = { singleFlight };
