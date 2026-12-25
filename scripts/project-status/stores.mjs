// Reads the app review states from Apple and Google with API keys and writes them into manual.json.
// Reads only. A store without a key keeps its last known states. Keys live in ~/.config/project-status (not in git).
import crypto from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const data = process.env.PROJECT_STATUS_DATA, keys = process.env.PROJECT_STATUS_KEYS, file = path.join(data, 'manual.json');
const cfg = JSON.parse(fs.readFileSync(path.join(data, 'projects.json'), 'utf8')), manual = JSON.parse(fs.readFileSync(file, 'utf8'));
const all = [...Object.values(cfg.projects), ...(cfg.apps ?? [])], now = Math.floor(Date.now() / 1000), at = new Date().toISOString();
const b64 = (x) => Buffer.from(typeof x === 'string' ? x : JSON.stringify(x)).toString('base64url');
const get = async (url, token) => { const r = await fetch(url, { headers: { authorization: 'Bearer ' + token }, signal: AbortSignal.timeout(30000) }), j = await r.json().catch(() => ({})); if (!r.ok) throw new Error(`${r.status} ${j.errors?.[0]?.title ?? j.error?.message ?? ''}`.trim().slice(0, 200)); return j; };
manual.stores ??= {}; const missed = [];

async function apple() {
  const p8 = path.join(keys, 'apple.p8'), { APPLE_KEY_ID: kid, APPLE_ISSUER_ID: iss } = process.env;
  if (!fs.existsSync(p8) || !kid || !iss) throw new Error('no key on the server yet');
  const body = `${b64({ alg: 'ES256', kid, typ: 'JWT' })}.${b64({ iss, iat: now, exp: now + 900, aud: 'appstoreconnect-v1' })}`;
  const token = `${body}.${crypto.sign('sha256', Buffer.from(body), { key: fs.readFileSync(p8, 'utf8'), dsaEncoding: 'ieee-p1363' }).toString('base64url')}`;
  const base = 'https://api.appstoreconnect.apple.com/v1', apps = (await get(`${base}/apps?limit=100&fields[apps]=name`, token)).data, out = {};
  for (const a of all.map((p) => p.apple).filter(Boolean)) {
    const app = apps.find((x) => x.id === a.id) ?? apps.find((x) => x.attributes.name === a.name); if (!app) { missed.push(`Apple: ${a.name} is not in the account`); continue; }
    const v = (await get(`${base}/apps/${app.id}/appStoreVersions?limit=20&fields[appStoreVersions]=versionString,appVersionState,createdDate`, token)).data.sort((x, y) => new Date(y.attributes.createdDate) - new Date(x.attributes.createdDate))[0];
    if (v) out[a.name] = v.attributes.appVersionState.toLowerCase().split('_').map((w) => (w === 'for' ? w : w[0].toUpperCase() + w.slice(1))).join(' '); // WAITING_FOR_REVIEW -> Waiting for Review
  }
  manual.stores.apple = { ...manual.stores.apple, ...out }; manual.stores.appleReadAt = at; console.log('Apple:', JSON.stringify(out));
}

async function google() {
  const f = path.join(keys, 'google.json'); if (!fs.existsSync(f)) throw new Error('no key on the server yet');
  const sa = JSON.parse(fs.readFileSync(f, 'utf8')), body = `${b64({ alg: 'RS256', typ: 'JWT', kid: sa.private_key_id })}.${b64({ iss: sa.client_email, scope: 'https://www.googleapis.com/auth/androidpublisher', aud: 'https://oauth2.googleapis.com/token', iat: now, exp: now + 900 })}`;
  const r = await fetch('https://oauth2.googleapis.com/token', { method: 'POST', body: new URLSearchParams({ grant_type: 'urn:ietf:params:oauth:grant-type:jwt-bearer', assertion: `${body}.${crypto.sign('sha256', Buffer.from(body), sa.private_key).toString('base64url')}` }), signal: AbortSignal.timeout(30000) }), t = await r.json();
  if (!t.access_token) throw new Error(`Google refused the key: ${t.error ?? r.status}`);
  const out = {};
  for (const g of all.map((p) => p.google).filter(Boolean)) {
    // Google limits how often releases can be listed: stop at the first track that settles the state.
    const has = {}, list = async (track) => { try { return (await get(`https://androidpublisher.googleapis.com/androidpublisher/v3/applications/${g.id}/tracks/${track}/releases`, t.access_token)).releases ?? []; } catch (e) { if (e.message.startsWith('404')) return []; throw e; } };
    try {
      for (const track of ['production', 'beta', 'alpha', 'internal']) {
        has[track] = (await list(track)).map((x) => x.releaseLifecycleState.replace('RELEASE_LIFECYCLE_STATE_', ''));
        if (has[track].some((s) => ['PUBLISHED', 'IN_REVIEW', 'NOT_APPROVED'].includes(s))) break;
      }
    } catch (e) { missed.push(`Google: ${g.name} (${e.message})`); continue; } // a half-read app keeps its last known state
    const is = (track, s) => has[track]?.includes(s);
    out[g.name] = ['production', 'beta', 'alpha'].some((x) => is(x, 'NOT_APPROVED')) ? 'Rejected' : is('production', 'PUBLISHED') ? 'Production' : is('production', 'IN_REVIEW') ? 'In review for production' : is('beta', 'PUBLISHED') ? 'Open testing' : is('alpha', 'PUBLISHED') ? 'Closed testing' : is('alpha', 'IN_REVIEW') || is('beta', 'IN_REVIEW') ? 'In review for closed testing' : is('internal', 'PUBLISHED') ? 'Internal testing' : manual.stores.google?.[g.name];
  }
  if (!Object.keys(out).length) throw new Error(missed.pop() ?? 'no app could be read');
  manual.stores.google = { ...manual.stores.google, ...out }; manual.stores.googleReadAt = at; console.log('Google:', JSON.stringify(out));
}

for (const [name, read] of [['Apple', apple], ['Google', google]]) try { await read(); } catch (e) { missed.push(`${name}: ${e.message.replace(name + ': ', '')}`); }
manual.stores.appleReadAt ??= manual.stores.readAt; manual.stores.googleReadAt ??= manual.stores.readAt;
fs.writeFileSync(file + '.new', JSON.stringify(manual, null, 1) + '\n'); fs.renameSync(file + '.new', file);
for (const m of missed) console.log('MISSED ' + m);
