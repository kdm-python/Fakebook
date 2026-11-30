const exerciseSelect = document.getElementById("exerciseSelect");
const schoolName = document.getElementById("schoolName");
const exerciseHeading = document.getElementById("exerciseHeading");
const exerciseDescription = document.getElementById("exerciseDescription");
const runButton = document.getElementById("runButton");
const stopButton = document.getElementById("stopButton");
const clearButton = document.getElementById("clearButton");
const connectionStatus = document.getElementById("connectionStatus");
const consoleWindow = document.getElementById("consoleWindow");
const consoleOutput = document.getElementById("consoleOutput");
const inputForm = document.getElementById("inputForm");
const userInput = document.getElementById("userInput");
const passwordHistory = document.getElementById("passwordHistory");
const passwordAttempts = document.getElementById("passwordAttempts");
const passwordAttemptCount = document.getElementById("passwordAttemptCount");

let exercises = [];
let socket = null;
let runId = null;
let outputCursor = 0;
let polling = false;
let socketTimer = null;
let stopRequested = false;
let inputQueue = Promise.resolve();
let runFinished = true;
let currentPrompt = "";
let attemptedPasswords = [];
let pendingPassword = null;
let passwordAttemptsTotal = 0;
let isPasswordInput = false;

function resetPasswordHistory() {
  attemptedPasswords = [];
  pendingPassword = null;
  passwordAttemptsTotal = 0;
  passwordAttemptCount.textContent = "0";
  passwordAttempts.replaceChildren();
  passwordHistory.classList.add("hidden");
}

function recordPasswordAttempt(value) {
  attemptedPasswords.unshift(value);
  attemptedPasswords = attemptedPasswords.slice(0, 20);
  passwordAttemptsTotal += 1;
  passwordAttemptCount.textContent = String(passwordAttemptsTotal);
  passwordAttempts.replaceChildren(
    ...attemptedPasswords.map((password) => {
      const item = document.createElement("li");
      const attempt = document.createElement("code");
      attempt.textContent = password;
      item.append(attempt);
      return item;
    }),
  );
  passwordHistory.classList.remove("hidden");
}

function setPasswordMode(isPassword) {
  isPasswordInput = isPassword;
  userInput.type = "text";
  userInput.autocomplete = "off";
}

function setStatus(text, state) {
  connectionStatus.textContent = text;
  connectionStatus.dataset.state = state;
}

function setRunning(isRunning) {
  runFinished = !isRunning;
  runButton.disabled = isRunning || exercises.length === 0;
  stopButton.disabled = !isRunning;
  exerciseSelect.disabled = isRunning || exercises.length === 0;
  inputForm.classList.toggle("hidden", !isRunning);

  if (isRunning) {
    userInput.value = "";
    currentPrompt = "";
    setPasswordMode(false);
    userInput.focus();
    setStatus("Running", "running");
  } else {
    setPasswordMode(false);
  }
}

function writeOutput(text) {
  consoleOutput.textContent += text;
  consoleWindow.scrollTop = consoleWindow.scrollHeight;
}

function clearConsole() {
  consoleOutput.textContent = "";
}

function selectedExercise() {
  return exercises.find((exercise) => exercise.id === exerciseSelect.value);
}

function updateExerciseDescription() {
  const exercise = selectedExercise();
  exerciseDescription.textContent = exercise?.description ?? "";
}

async function loadExercises() {
  try {
    const response = await fetch("/api/exercises", {
      headers: { Accept: "application/json" },
    });
    if (!response.ok) {
      throw new Error(`Server returned ${response.status}`);
    }

    const data = await response.json();
    exercises = data.exercises ?? [];
    schoolName.textContent = data.school.title;
    document.title = `${data.school.title} · Python Exercise Runner`;

    exerciseSelect.replaceChildren(
      ...exercises.map((exercise) => {
        const option = document.createElement("option");
        option.value = exercise.id;
        option.textContent = exercise.title;
        return option;
      }),
    );

    if (exercises.length === 0) {
      exerciseSelect.innerHTML = "<option>No exercises available</option>";
      exerciseDescription.textContent = "No exercises are configured on the server.";
      setStatus("No exercises", "error");
      return;
    }

    const exerciseId = decodeURIComponent(window.location.pathname.slice(1).replace(/\/$/, ""));
    if (exerciseId) {
      const exercise = exercises.find((item) => item.id === exerciseId);
      if (!exercise) {
        throw new Error("This exercise is not available for this school.");
      }
      exerciseSelect.value = exerciseId;
      exerciseHeading.textContent = exercise.title;
    }

    exerciseSelect.disabled = false;
    runButton.disabled = false;
    updateExerciseDescription();
    setStatus("Ready", "ready");
    const saved = sessionStorage.getItem("activeExerciseRun");
    if (saved) {
      const active = JSON.parse(saved);
      if (exercises.some((item) => item.id === active.exerciseId)) {
        exerciseSelect.value = active.exerciseId;
        updateExerciseDescription();
        runId = active.runId;
        outputCursor = 0;
        clearConsole();
        resetPasswordHistory();
        setRunning(true);
        connectOutput();
      }
    }
  } catch (error) {
    exerciseDescription.textContent = "The exercise server could not be reached.";
    clearConsole();
    writeOutput(`Connection error: ${error.message}`);
    setStatus("Offline", "error");
  }
}

async function requestJSON(url, options = {}) {
  const response = await fetch(url, {
    cache: "no-store",
    credentials: "same-origin",
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json", "X-Exercise-Request": "1" } : {}),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const error = new Error(`Server returned ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response.json();
}

const delay = (milliseconds) => new Promise((resolve) => window.setTimeout(resolve, milliseconds));

async function startRun() {
  const exercise = selectedExercise();
  if (!exercise || !runFinished) {
    return;
  }

  const requestId = crypto.randomUUID();
  clearConsole();
  resetPasswordHistory();
  setRunning(true);
  stopRequested = false;
  outputCursor = 0;
  runId = null;
  try {
    // Retrying this request ID returns the same run if the response was lost.
    while (true) {
      try {
        const data = await requestJSON("/api/runs", {
          method: "POST",
          body: JSON.stringify({ exercise_id: exercise.id, request_id: requestId }),
        });
        runId = data.runId;
        break;
      } catch (error) {
        if (error.status && error.status < 500) throw error;
        setStatus("Reconnecting", "loading");
        await delay(1000);
      }
    }
    sessionStorage.setItem("activeExerciseRun", JSON.stringify({
      runId, exerciseId: exercise.id,
    }));
    connectOutput();
    if (stopRequested) stopRun();
  } catch (error) {
    setRunning(false);
    writeOutput(`Connection error: ${error.message}\n`);
    setStatus("Connection error", "error");
  }
}

function handleEvent(message) {
  if (!Number.isInteger(message.seq) || message.seq <= outputCursor) return;
  if (message.seq !== outputCursor + 1) {
    beginPolling();
    return;
  }
  outputCursor = message.seq;
  if (message.type === "output") {
    writeOutput(message.text);
    currentPrompt += message.text;
    const currentLine = currentPrompt.slice(currentPrompt.lastIndexOf("\n") + 1);
    const isPasswordPrompt = /\bpassword\b/i.test(currentLine);
    if (isPasswordPrompt && pendingPassword !== null) {
      recordPasswordAttempt(pendingPassword);
      pendingPassword = null;
    }
    setPasswordMode(isPasswordPrompt);
  } else if (message.type === "completed") {
    finishRun(message);
  }
}

function connectOutput() {
  if (!runId || runFinished) return;
  const targetRun = runId;
  if (!window.WebSocket) {
    beginPolling();
    return;
  }
  const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  const url = `${protocol}//${window.location.host}/api/runs/${encodeURIComponent(runId)}/stream?after=${outputCursor}`;
  try {
    socket = new WebSocket(url);
  } catch {
    beginPolling();
    return;
  }
  const connection = socket;
  let timer;
  const watchConnection = (milliseconds) => {
    window.clearTimeout(timer);
    timer = window.setTimeout(() => {
      if (runId === targetRun && !runFinished) beginPolling();
    }, milliseconds);
    socketTimer = timer;
  };
  watchConnection(2000);
  connection.addEventListener("open", () => watchConnection(5000));
  connection.addEventListener("message", (event) => {
    if (runId !== targetRun || runFinished) return;
    watchConnection(5000);
    try {
      handleEvent(JSON.parse(event.data));
    } catch {
      beginPolling();
    }
  });
  connection.addEventListener("close", () => {
    window.clearTimeout(timer);
    if (runId === targetRun && !runFinished) beginPolling();
  });
  connection.addEventListener("error", () => {
    if (runId === targetRun && !runFinished) beginPolling();
  });
}

function beginPolling() {
  if (polling || runFinished || !runId) return;
  polling = true;
  window.clearTimeout(socketTimer);
  if (socket) {
    socket.close();
    socket = null;
  }
  pollOutput();
}

async function pollOutput() {
  const targetRun = runId;
  let failures = 0;
  while (polling && !runFinished && runId === targetRun) {
    try {
      const data = await requestJSON(`/api/runs/${encodeURIComponent(targetRun)}/events?after=${outputCursor}`);
      if (runId !== targetRun || runFinished) return;
      failures = 0;
      for (const event of data.events) handleEvent(event);
      if (runFinished) return;
      await delay(data.events.length ? 100 : 1000);
    } catch (error) {
      if (runId !== targetRun || runFinished) return;
      if (error.status === 401 || error.status === 404) {
        writeOutput("\nThe exercise session expired.\n");
        sessionStorage.removeItem("activeExerciseRun");
        polling = false;
        runId = null;
        setRunning(false);
        setStatus("Stopped", "error");
        return;
      }
      setStatus("Reconnecting", "loading");
      failures += 1;
      await delay(Math.min(5000, failures * 1000));
    }
  }
}

function finishRun(message) {
  polling = false;
  window.clearTimeout(socketTimer);
  if (socket) socket.close();
  socket = null;
  sessionStorage.removeItem("activeExerciseRun");
  runId = null;
  if (!message.success && pendingPassword !== null) {
    recordPasswordAttempt(pendingPassword);
  }
  pendingPassword = null;
  setRunning(false);

  if (message.reason === "stopped") {
    writeOutput("\nExercise stopped.\n");
    setStatus("Stopped", "ready");
  } else if (message.reason === "output_limit") {
    writeOutput("\nExercise stopped after producing too much output.\n");
    setStatus("Output limit", "error");
  } else if (message.reason === "timeout" || message.reason === "disconnected") {
    writeOutput("\nExercise session expired.\n");
    setStatus("Stopped", "error");
  } else if (message.error) {
    setStatus("Program error", "error");
  } else if (message.success) {
    setStatus("Completed", "success");
  } else {
    setStatus("Finished", "ready");
  }

  if (message.success && message.successPath) {
    window.setTimeout(() => {
      window.location.assign(message.successPath);
    }, 350);
  }
}

async function stopRun() {
  if (runFinished) return;
  stopRequested = true;
  stopButton.disabled = true;
  setStatus("Stopping", "loading");
  if (!runId) return;
  while (!runFinished) {
    try {
      await requestJSON(`/api/runs/${encodeURIComponent(runId)}/stop`, {
        method: "POST", body: "{}",
      });
      return;
    } catch (error) {
      if (error.status) return;
      await delay(1000);
    }
  }
}

inputForm.addEventListener("submit", (event) => {
  event.preventDefault();
  if (!runId || runFinished || stopRequested) {
    return;
  }

  const value = userInput.value;
  const isPassword = isPasswordInput;
  const actionId = crypto.randomUUID();
  const targetRun = runId;
  inputQueue = inputQueue.then(async () => {
    while (!runFinished && runId === targetRun) {
      try {
        await requestJSON(`/api/runs/${encodeURIComponent(targetRun)}/input`, {
          method: "POST", body: JSON.stringify({ value, action_id: actionId }),
        });
        return;
      } catch (error) {
        if (error.status && error.status !== 503) {
          setStatus("Input error", "error");
          return;
        }
        setStatus("Reconnecting", "loading");
        await delay(1000);
      }
    }
  });
  if (isPassword) {
    pendingPassword = value;
  }
  writeOutput(`${value}\n`);
  userInput.value = "";
  currentPrompt = "";
  setPasswordMode(false);
  userInput.focus();
});

exerciseSelect.addEventListener("change", () => {
  updateExerciseDescription();
  const exercise = selectedExercise();
  if (exercise) {
    window.history.pushState({}, "", `/${encodeURIComponent(exercise.id)}`);
    exerciseHeading.textContent = exercise.title;
  }
});
window.addEventListener("popstate", () => {
  const exerciseId = window.location.pathname.slice(1).replace(/\/$/, "");
  const exercise = exercises.find((item) => item.id === exerciseId);
  if (exercise) exerciseSelect.value = exercise.id;
  exerciseHeading.textContent = exercise?.title ?? "Choose a Python exercise";
  updateExerciseDescription();
});
runButton.addEventListener("click", startRun);
stopButton.addEventListener("click", stopRun);
clearButton.addEventListener("click", clearConsole);

loadExercises();
