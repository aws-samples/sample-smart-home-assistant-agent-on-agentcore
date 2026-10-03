import { getIdToken } from '../auth/CognitoAuth';
import { getConfig } from '../config';

/**
 * "My files": the user's long-lived file space (spec 2026-10-03-user-files-s3-files).
 *
 * The same objects the user-files agent reads and writes through its Amazon S3 Files
 * mount, reached here through the S3 API: the admin API lists the caller's own
 * prefix and presigns one download or one upload at a time (cdk/lambda/admin-api/
 * my_files.py). No user id or prefix is sent; the server builds the prefix from the
 * verified token. Unlike the session workspace (workspaceFiles.ts), nothing here
 * goes through the runtime command API, and the files outlive the login.
 */

export interface MyFile {
  name: string;
  key: string;
  bytes: number;
  modified: string;
}

export const MAX_UPLOAD_BYTES = 10 * 1024 * 1024; // shared/file_space.py MAX_UPLOAD_BYTES

function base(): string {
  const url = getConfig().adminApiUrl || '';
  return url.endsWith('/') ? url.slice(0, -1) : url;
}

async function call(path: string, init: RequestInit = {}): Promise<any> {
  const token = await getIdToken();
  const res = await fetch(`${base()}${path}`, {
    ...init,
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', ...(init.headers || {}) },
  });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.message || body.error || `request failed (${res.status})`);
  return body;
}

export async function listMyFiles(): Promise<MyFile[]> {
  const body = await call('/sessions?action=my-files');
  return Array.isArray(body.files) ? body.files : [];
}

export async function myFileDownloadUrl(key: string): Promise<string> {
  const body = await call(`/sessions?action=my-file-url&key=${encodeURIComponent(key)}`);
  return body.url;
}

/** Upload one file into the caller's `uploads/`. S3 enforces the size cap. */
export async function uploadMyFile(file: File): Promise<string> {
  if (file.size < 1 || file.size > MAX_UPLOAD_BYTES) {
    throw new Error(`files must be 1 byte to ${MAX_UPLOAD_BYTES / 1024 / 1024} MB`);
  }
  const policy = await call('/sessions?action=my-file-upload', {
    method: 'POST',
    body: JSON.stringify({ name: file.name, size: file.size }),
  });
  const form = new FormData();
  Object.entries(policy.fields as Record<string, string>).forEach(([k, v]) => form.append(k, v));
  form.append('file', file); // S3 requires the file to be the last field
  const res = await fetch(policy.url, { method: 'POST', body: form });
  if (!res.ok) throw new Error(`upload rejected by storage (${res.status})`);
  return policy.name as string;
}
