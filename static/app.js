"use strict";

const form = document.querySelector("#download-form");
const input = document.querySelector("#video-url");
const button = document.querySelector("#download-button");
const panel = document.querySelector("#status-panel");
const status = document.querySelector("#status");
const progress = document.querySelector("#progress");
const fileLink = document.querySelector("#file-link");

function show(message, state, amount = null) {
  panel.hidden = false;
  panel.dataset.state = state;
  status.textContent = message;
  progress.hidden = state === "failed" || state === "ready";
  if (typeof amount === "number") progress.value = amount;
  else progress.removeAttribute("value");
}

async function api(path, options) {
  const response = await fetch(path, { ...options, cache: "no-store" });
  if (!(response.headers.get("content-type") || "").includes("application/json")) {
    throw new Error("The service is starting. Please try again in a moment.");
  }
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "Something went wrong. Please try again.");
  return data;
}

async function waitForVideo(id) {
  const path = `/api/jobs/${encodeURIComponent(id)}`;
  while (true) {
    await new Promise((resolve) => setTimeout(resolve, 1500));
    const job = await api(path);
    show(job.message, job.state, job.progress);
    if (job.state === "failed") return;
    if (job.state === "ready") {
      if (job.download !== `${path}/file`) throw new Error("Your download link expired. Try again.");
      fileLink.href = job.download;
      fileLink.hidden = false;
      fileLink.click();
      return;
    }
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (button.disabled) return;
  const url = input.value.trim();
  if (!url) return;
  button.disabled = true;
  button.firstChild.textContent = "Working… ";
  fileLink.hidden = true;
  show("Opening the video link…", "working");
  try {
    const job = await api("/api/jobs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    });
    await waitForVideo(job.id);
  } catch (error) {
    show(error instanceof TypeError ? "Connection interrupted. Check your internet and try again." : error.message, "failed");
  } finally {
    button.disabled = false;
    button.firstChild.textContent = "Download ";
  }
});
