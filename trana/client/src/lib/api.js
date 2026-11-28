/**
 * Single place the frontend talks to the backend. Paths are relative, so the
 * same code works behind the Vite dev proxy and behind Express in production.
 */

export class ApiError extends Error {
  constructor(message, { fieldErrors = {}, status = 0 } = {}) {
    super(message);
    this.name = "ApiError";
    this.fieldErrors = fieldErrors;
    this.status = status;
  }
}

export async function submitContact(payload) {
  let response;

  try {
    response = await fetch("/api/contact", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
  } catch {
    throw new ApiError("We could not reach the server. Check your connection and try again.");
  }

  const data = await response.json().catch(() => ({}));

  if (!response.ok) {
    throw new ApiError(data.message || "Something went wrong. Please try again.", {
      fieldErrors: data.errors || {},
      status: response.status,
    });
  }

  return data;
}
