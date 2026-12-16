import { createHash, createSign } from "node:crypto";
import { loadConnectedDriveRefreshToken } from "./drive-connected-session.js";

export interface DriveUploadResult {
  fileId: string;
  name: string;
  size: number | null;
  checksumSha256: string;
  checksumMd5: string;
  reusedExisting: boolean;
}

function b64url(value: string | Buffer): string {
  return Buffer.from(value).toString("base64").replace(/=/g, "").replace(/\+/g, "-").replace(/\//g, "_");
}

function requiredEnv(name: string): string {
  const value = process.env[name]?.trim();
  if (!value) throw new Error(`${name}_NOT_SET`);
  return value;
}

function firstEnv(...names: string[]): string | null {
  for (const name of names) {
    const value = process.env[name]?.trim();
    if (value) return value;
  }
  return null;
}

async function getOAuthAccessToken(signal?: AbortSignal): Promise<string> {
  const clientId = firstEnv("GOOGLE_CLIENT_ID", "GOOGLE_DRIVE_CLIENT_ID");
  const clientSecret = firstEnv("GOOGLE_CLIENT_SECRET", "GOOGLE_DRIVE_CLIENT_SECRET");
  const refreshToken = clientId && clientSecret ? await loadConnectedDriveRefreshToken(clientId, clientSecret) ?? firstEnv("GOOGLE_REFRESH_TOKEN", "GOOGLE_DRIVE_REFRESH_TOKEN") : null;
  if (!clientId || !clientSecret || !refreshToken) throw new Error("GOOGLE_DRIVE_OAUTH_NOT_CONFIGURED");

  const response = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    signal,
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body: new URLSearchParams({
      client_id: clientId,
      client_secret: clientSecret,
      refresh_token: refreshToken,
      grant_type: "refresh_token",
    }),
  });
  const json = await response.json() as { access_token?: string; error?: string; error_description?: string };
  if (!response.ok || !json.access_token) {
    throw new Error(`GOOGLE_OAUTH_TOKEN_FAILED:${json.error || response.status}:${json.error_description || "unknown"}`);
  }
  return json.access_token;
}

async function getServiceAccountAccessToken(signal?: AbortSignal): Promise<string> {
  const clientEmail = requiredEnv("GOOGLE_DRIVE_SERVICE_ACCOUNT_EMAIL");
  const privateKey = requiredEnv("GOOGLE_DRIVE_SERVICE_ACCOUNT_PRIVATE_KEY").replace(/\\n/g, "\n");
  const now = Math.floor(Date.now() / 1000);
  const header = b64url(JSON.stringify({ alg: "RS256", typ: "JWT" }));
  const claim = b64url(JSON.stringify({
    iss: clientEmail,
    scope: "https://www.googleapis.com/auth/drive.file",
    aud: "https://oauth2.googleapis.com/token",
    iat: now,
    exp: now + 3600,
  }));
  const unsigned = `${header}.${claim}`;
  const signer = createSign("RSA-SHA256");
  signer.update(unsigned);
  signer.end();
  const assertion = `${unsigned}.${b64url(signer.sign(privateKey))}`;

  const body = new URLSearchParams({
    grant_type: "urn:ietf:params:oauth:grant-type:jwt-bearer",
    assertion,
  });
  const response = await fetch("https://oauth2.googleapis.com/token", {
    method: "POST",
    signal,
    headers: { "content-type": "application/x-www-form-urlencoded" },
    body,
  });
  const json = await response.json() as { access_token?: string; error?: string; error_description?: string };
  if (!response.ok || !json.access_token) {
    throw new Error(`GOOGLE_TOKEN_FAILED:${json.error || response.status}:${json.error_description || "unknown"}`);
  }
  return json.access_token;
}

async function getDriveAccessToken(signal?: AbortSignal): Promise<string> {
  const hasOAuth = Boolean(
    firstEnv("GOOGLE_CLIENT_ID", "GOOGLE_DRIVE_CLIENT_ID") &&
    firstEnv("GOOGLE_CLIENT_SECRET", "GOOGLE_DRIVE_CLIENT_SECRET") &&
    (firstEnv("GOOGLE_REFRESH_TOKEN", "GOOGLE_DRIVE_REFRESH_TOKEN") || process.env.DATABASE_URL?.trim())
  );
  if (hasOAuth) return getOAuthAccessToken(signal);

  const hasServiceAccount = Boolean(
    process.env.GOOGLE_DRIVE_SERVICE_ACCOUNT_EMAIL?.trim() &&
    process.env.GOOGLE_DRIVE_SERVICE_ACCOUNT_PRIVATE_KEY?.trim()
  );
  if (hasServiceAccount) return getServiceAccountAccessToken(signal);

  throw new Error("GOOGLE_DRIVE_AUTH_NOT_CONFIGURED");
}

export function eodArchiveChecksum(payloadJson: string): string {
  return createHash("sha256").update(payloadJson, "utf8").digest("hex");
}

const maxReplayArchiveBytes = 32 * 1024 * 1024;

export async function downloadVerifiedEodArchive(fileId: string, checksum: string): Promise<unknown> {
  if (!/^[A-Za-z0-9_-]+$/.test(fileId) || !/^[a-f0-9]{64}$/.test(checksum)) {
    throw new Error("DRIVE_EOD_RECEIPT_INVALID");
  }
  const signal = AbortSignal.timeout(25_000);
  const token = await getDriveAccessToken(signal);
  const response = await fetch(`https://www.googleapis.com/drive/v3/files/${fileId}?alt=media`, {
    headers: { authorization: `Bearer ${token}` },
    signal,
  });
  if (!response.ok || !response.body) throw new Error("DRIVE_EOD_READ_FAILED");
  const reader = response.body.getReader();
  try {
    if (Number(response.headers.get("content-length")) > maxReplayArchiveBytes) {
      throw new Error("DRIVE_EOD_ARCHIVE_TOO_LARGE");
    }
    const hash = createHash("sha256");
    const chunks: Uint8Array[] = [];
    let total = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      total += value.byteLength;
      if (total > maxReplayArchiveBytes) throw new Error("DRIVE_EOD_ARCHIVE_TOO_LARGE");
      hash.update(value);
      chunks.push(value);
    }
    if (hash.digest("hex") !== checksum) throw new Error("DRIVE_EOD_CHECKSUM_MISMATCH");
    return JSON.parse(Buffer.concat(chunks, total).toString("utf8"));
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

function md5(payloadJson: string): string {
  return createHash("md5").update(payloadJson, "utf8").digest("hex");
}

type DriveFile = {
  id?: string;
  name?: string;
  size?: string;
  md5Checksum?: string;
  trashed?: boolean;
  parents?: string[];
  appProperties?: Record<string, string>;
};

async function verifyDriveFile(token: string, fileId: string, fileName: string, folderId: string, checksumSha256: string, checksumMd5: string): Promise<DriveFile> {
  const verify = await fetch(`https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?fields=id,name,size,md5Checksum,trashed,parents,appProperties`, {
    headers: { authorization: `Bearer ${token}` },
  });
  const checked = await verify.json() as DriveFile & { error?: { message?: string } };
  if (!verify.ok) throw new Error(`DRIVE_VERIFY_FAILED:${checked.error?.message || verify.status}`);
  if (checked.id !== fileId || checked.name !== fileName || checked.trashed === true) throw new Error("DRIVE_VERIFY_METADATA_MISMATCH");
  if (!checked.parents?.includes(folderId)) throw new Error("DRIVE_VERIFY_WRONG_FOLDER");
  if (checked.appProperties?.checksumSha256 !== checksumSha256) throw new Error("DRIVE_VERIFY_CHECKSUM_TAG_MISMATCH");
  if (!checked.md5Checksum || checked.md5Checksum !== checksumMd5) throw new Error("DRIVE_VERIFY_CONTENT_CHECKSUM_MISMATCH");
  // Read the actual bytes: metadata tags alone are not a restore proof.
  const download = await fetch(`https://www.googleapis.com/drive/v3/files/${encodeURIComponent(fileId)}?alt=media`, {
    headers: { authorization: `Bearer ${token}` },
  });
  if (!download.ok) throw new Error(`DRIVE_READBACK_FAILED:${download.status}`);
  const bytes = Buffer.from(await download.arrayBuffer());
  if (createHash("sha256").update(bytes).digest("hex") !== checksumSha256) throw new Error("DRIVE_READBACK_SHA256_MISMATCH");
  if (checked.size !== undefined && Number(checked.size) !== bytes.length) throw new Error("DRIVE_READBACK_SIZE_MISMATCH");
  return checked;
}

export async function uploadEodArchiveToDrive(tradingDate: string, payloadJson: string): Promise<DriveUploadResult> {
  return uploadArchiveBytes(tradingDate, `optionpilot-eod-${tradingDate}.json`, Buffer.from(payloadJson),
    "application/json", JSON.parse(payloadJson).schemaVersion || "EOD_ARCHIVE_V1");
}

/** Dedicated immutable SHADOW sidecar; never replaces a market EOD archive. */
export async function uploadBnfReplayToDrive(tradingDate:string,fileName:string,bytes:Buffer):Promise<DriveUploadResult>{
  if(!/^\d{4}-\d{2}-\d{2}$/.test(tradingDate)||
     !new RegExp('^bnf-shadow-replay-'+tradingDate+'-[a-f0-9]{32}\\.jsonl\\.gz$').test(fileName)||
     bytes.length===0||bytes.length>64*1024*1024)throw Error('BNF_REPLAY_ARTIFACT_INVALID');
  return uploadArchiveBytes(tradingDate,fileName,bytes,'application/gzip','BNF_SHADOW_REPLAY_V1');
}

async function uploadArchiveBytes(tradingDate:string,fileName:string,bytes:Buffer,mimeType:string,schemaVersion:string):Promise<DriveUploadResult>{
  const folderId = requiredEnv("GOOGLE_DRIVE_EOD_FOLDER_ID");
  const token = await getDriveAccessToken();
  const checksumSha256 = createHash("sha256").update(bytes).digest("hex");
  const checksumMd5 = createHash("md5").update(bytes).digest("hex");

  const q = encodeURIComponent(`trashed = false and '${folderId}' in parents and appProperties has { key='tradingDate' and value='${tradingDate}' } and appProperties has { key='checksumSha256' and value='${checksumSha256}' }`);
  const existingResponse = await fetch(`https://www.googleapis.com/drive/v3/files?q=${q}&fields=files(id,name,size,md5Checksum,trashed,parents,appProperties)&pageSize=10`, {
    headers: { authorization: `Bearer ${token}` },
  });
  const existingJson = await existingResponse.json() as { files?: DriveFile[]; error?: { message?: string } };
  if (!existingResponse.ok) throw new Error(`DRIVE_LOOKUP_FAILED:${existingJson.error?.message || existingResponse.status}`);
  const existing = existingJson.files?.find((f) => f.id && f.name === fileName);
  if (existing?.id) {
    const checked = await verifyDriveFile(token, existing.id, fileName, folderId, checksumSha256, checksumMd5);
    return {
      fileId: existing.id,
      name: checked.name || fileName,
      size: checked.size ? Number(checked.size) : null,
      checksumSha256,
      checksumMd5,
      reusedExisting: true,
    };
  }

  const boundary = `optionpilot_${Date.now()}_${Math.random().toString(16).slice(2)}`;
  const metadata = JSON.stringify({
    name: fileName,
    parents: [folderId],
    appProperties: { tradingDate, checksumSha256, schemaVersion },
  });
  const multipart = Buffer.concat([
    Buffer.from(`--${boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n${metadata}\r\n`),
    Buffer.from(`--${boundary}\r\nContent-Type: ${mimeType}\r\n\r\n`), bytes,
    Buffer.from(`\r\n--${boundary}--`),
  ]);

  const upload = await fetch("https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,name,size,md5Checksum,trashed,appProperties", {
    method: "POST",
    headers: {
      authorization: `Bearer ${token}`,
      "content-type": `multipart/related; boundary=${boundary}`,
    },
    body: multipart,
  });
  const created = await upload.json() as DriveFile & { error?: { message?: string } };
  if (!upload.ok || !created.id) throw new Error(`DRIVE_UPLOAD_FAILED:${created.error?.message || upload.status}`);

  const checked = await verifyDriveFile(token, created.id, fileName, folderId, checksumSha256, checksumMd5);
  return {
    fileId: created.id,
    name: checked.name || fileName,
    size: checked.size ? Number(checked.size) : null,
    checksumSha256,
    checksumMd5,
    reusedExisting: false,
  };
}
