// File storage lives in Cloudflare R2. The browser never talks to R2 directly: it sends the
// file to the backend, which stores it inside the signed-in user's own folder
// (users/{user}/pdfs | insight-canvas | audio-podcast | visual-podcast) and returns its
// public URL. Deleting a file is done by the backend's DELETE routes.

/**
 * @param {object} o
 * @param {string} o.backendUrl
 * @param {() => Promise<string>} o.getToken   Clerk token getter
 * @param {'pdf'|'insight-canvas'|'audio-podcast'} o.kind
 * @param {Blob|File} o.file
 * @param {string} [o.filename]
 * @param {string} [o.notebookId]   required for insight-canvas and audio-podcast
 * @param {string} [o.docId]        required for pdf
 * @returns {Promise<{url: string, size: number}>}
 */
export async function uploadToStorage({ backendUrl, getToken, kind, file, filename, notebookId = '', docId = '' }) {
  const form = new FormData();
  form.append('kind', kind);
  if (notebookId) form.append('notebook_id', notebookId);
  if (docId) form.append('doc_id', docId);
  form.append('file', file, filename || file.name || 'file');

  const token = await getToken();
  const res = await fetch(`${backendUrl}/storage/upload`, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}` },
    body: form,
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || `Upload failed (${res.status})`);
  }
  return res.json();
}
