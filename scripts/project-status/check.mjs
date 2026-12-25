// Checks every Vercel project of the account and writes status.json for the dashboard.
// Reads only: it changes nothing on Vercel, GitHub, the stores or the databases.
// projects.json = names, databases, store ids, standing notes, and "ignore" (projects left out), and "apps" (published apps without a site on Vercel). manual.json = what only a signed-in person or Claude can read.
import { exec } from 'node:child_process';
import fs from 'node:fs';
import net from 'node:net';
import tls from 'node:tls';
import { fileURLToPath } from 'node:url';
import path from 'node:path';

process.chdir(process.env.PROJECT_STATUS_DATA ?? path.dirname(fileURLToPath(import.meta.url)));
const read = (f, d) => { try { return JSON.parse(fs.readFileSync(f, 'utf8')); } catch (e) { if (d !== undefined && e.code === 'ENOENT') return d; throw e; } };
const cfg = read('projects.json'), manual = read('manual.json', { stores: {}, errors: {} }), before = read('status.json', null), ignored = new Set(cfg.ignore ?? []); // ignored = projects the user doesn't want to see
if (before) { const gone = new Set(before.projects.filter((p) => ignored.has(p.vercel_name)).map((p) => p.project)); before.projects = before.projects.filter((p) => !ignored.has(p.vercel_name)); before.changes = before.changes.filter((c) => !gone.has(c.project)); }
const now = new Date(), DAY = 864e5, notRead = [];
const day = (t) => new Date(t).toISOString().slice(0, 10);
const nice = (t) => new Date(t).toLocaleDateString('en-US', { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' });
const plural = (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`;

const run = (cmd) => new Promise((res) => exec(cmd, { timeout: 60000, maxBuffer: 5e7, windowsHide: true }, (e, out, err) => res({ out, err })));
const json = async (cmd) => { const r = await run(cmd); try { return JSON.parse(r.out); } catch { return { _error: (r.err || r.out || 'no answer').trim().slice(0, 200) }; } };
// With tokens (on the homelab) the APIs are called directly; without them, the signed-in command-line tools are used.
const api = async (url, token) => { try { const r = await fetch(url, { headers: { authorization: 'Bearer ' + token, 'user-agent': 'project-status' }, signal: AbortSignal.timeout(30000) }); const j = await r.json(); return r.ok ? j : { _error: `${r.status} ${j.message ?? j.error?.message ?? ''}`.trim() }; } catch (e) { return { _error: e.cause?.code ?? e.name }; } };
const { VERCEL_TOKEN, GITHUB_TOKEN } = process.env;
const vc = (p) => VERCEL_TOKEN ? api(`https://api.vercel.com${p}${p.includes('?') ? '&' : '?'}teamId=${cfg.team}`, VERCEL_TOKEN) : json(`npx --yes vercel@latest api "${p}${p.includes('?') ? '&' : '?'}teamId=${cfg.team}"`);
const gh = (p) => GITHUB_TOKEN ? api(`https://api.github.com/${p}`, GITHUB_TOKEN) : json(`gh api "${p}"`);
const get = async (url, opt = {}) => { const once = async () => { const t = Date.now(); try { const r = await fetch(url, { signal: AbortSignal.timeout(25000), ...opt }); return { status: r.status, url: r.url, body: await r.text(), ms: Date.now() - t }; } catch (e) { return { status: 0, error: e.cause?.code ?? e.name, body: '', ms: Date.now() - t }; } }; const a = await once(); return a.status && a.status < 500 ? a : (await new Promise((r) => setTimeout(r, 2500)), once()); };
const cert = (host) => new Promise((res) => { const s = tls.connect({ host, port: 443, servername: host, timeout: 10000 }, () => { const c = s.getPeerCertificate(); s.end(); res(c.valid_to ? new Date(c.valid_to).toISOString() : null); }); s.on('error', () => res(null)); s.on('timeout', () => { s.destroy(); res(null); }); });
const whois = (server, q) => new Promise((res) => { let s = ''; const c = net.connect(43, server, () => c.write(q + '\r\n')); c.setTimeout(12000, () => { c.destroy(); res(''); }); c.on('data', (d) => (s += d)); c.on('end', () => res(s)); c.on('error', () => res('')); });

// When a domain's registration ends: a date, 'gone' when nobody owns it, or null when it could not be read.
const rdap = { com: 'https://rdap.verisign.com/com/v1/domain/', net: 'https://rdap.verisign.com/net/v1/domain/', dev: 'https://pubapi.registry.google/rdap/domain/', app: 'https://pubapi.registry.google/rdap/domain/' };
const whoisServer = { mx: 'whois.mx', me: 'whois.nic.me' };
async function registration(domain) {
  const tld = domain.split('.').pop();
  if (rdap[tld]) { const r = await get(rdap[tld] + domain); if (r.status === 404) return 'gone'; try { return JSON.parse(r.body).events.find((e) => e.eventAction === 'expiration').eventDate; } catch { return null; } }
  if (whoisServer[tld]) { const t = await whois(whoisServer[tld], domain); if (/not found|no match|object_not_found/i.test(t)) return 'gone'; const m = t.match(/Expir\w*(?: Date| On)?:\s*([0-9T:.\-Z]+)/i); return m ? new Date(m[1]).toISOString() : null; }
  return null;
}

// Names, never values, of secrets that a site sends to every visitor inside its scripts.
async function leaks(site) {
  if (site.status !== 200) return null;
  const urls = [...site.body.matchAll(/<script[^>]+src="([^"]+)"/g)].map((m) => new URL(m[1], site.url)).filter((u) => u.origin === new URL(site.url).origin).slice(0, 25);
  const texts = [site.body, ...(await Promise.all(urls.map(async (u) => (await get(u)).body)))], names = new Set();
  for (const t of texts) for (const m of t.matchAll(/["']?([A-Z][A-Z0-9_]*(?:CLIENT_SECRET|REFRESH_TOKEN|ACCESS_TOKEN|SERVICE_ROLE_KEY|PRIVATE_KEY|SECRET_KEY|API_SECRET))["']?\s*:\s*["'][^"']{8,}["']/g)) names.add(m[1]);
  return [...names];
}

const cell = (level, word, detail = '', url = null) => ({ level, word, detail, url });
// level: ok, wait (moving, nothing to do), look, fix, off (nothing there, or paused on purpose), unknown
const attention = [], renewals = [], stores = [];
const need = (group, project, area, problem, action, url = null, since = null) => attention.push({ group, project, area, problem, action, url, since });

async function database(d, label, deployed) {
  if (!d) return cell('off', 'None', 'This project has no database.');
  if (d.kind === 'unchecked') return cell('unknown', 'Not checked', `${d.name}. ${d.why}`);
  if (d.kind === 'supabase') {
    const url = `https://supabase.com/dashboard/project/${d.ref}`, r = await get(`https://${d.ref}.supabase.co/auth/v1/health`);
    if (!r.status || r.status === 540) {
      if (r.error && r.error !== 'ENOTFOUND') { notRead.push(`${label}: database`); return cell('unknown', 'Not read', `${d.name}. No answer (${r.error}).`, url); }
      if (d.pausedOnPurpose) return cell('off', 'Paused', `${d.name}. Paused on purpose to stay on the free plan.`, url);
      need('Look at', label, 'Database', `The database is paused${deployed ? ', so anything that needs saved data fails' : ''}.`, 'Restore it in Supabase if you still use this project. If not, take the site down.', url);
      return cell('look', 'Paused', `${d.name}. Supabase pauses unused free databases.`, url);
    }
    if (!d.probe) return cell('ok', 'Running', d.name, url);
  }
  const r = await get(d.probe), good = r.status === 200 && r.body.includes(d.ok), url = d.ref ? `https://supabase.com/dashboard/project/${d.ref}` : null;
  if (good) return cell('ok', 'Running', `${d.name}. The app reached it in this check.`, url);
  need('Fix now', label, 'Database', 'The app cannot reach its database.', `Open ${d.name} and the app's logs. The check page answered ${r.status || r.error}.`, url);
  return cell('fix', 'Not reached', `${d.name}. The check page answered ${r.status || r.error}.`, url);
}

const appleWords = { 'Ready for Distribution': ['ok', 'Live'], 'Waiting for Review': ['wait', 'Waiting for review'], 'In Review': ['wait', 'In review'], 'Pending Developer Release': ['look', 'Approved, release it'], 'Prepare for Submission': ['off', 'Draft'], Rejected: ['fix', 'Rejected'], 'Metadata Rejected': ['fix', 'Rejected'], 'Invalid Binary': ['fix', 'Broken upload'], 'Developer Rejected': ['look', 'Withdrawn'] };
const googleWords = { Production: ['ok', 'Live'], 'In review for closed testing': ['wait', 'In review'], 'In review for production': ['wait', 'In review'], 'Closed testing': ['wait', 'Closed test'], 'Open testing': ['wait', 'Open test'], 'Internal testing': ['off', 'Internal test'], Rejected: ['fix', 'Rejected'], Suspended: ['fix', 'Suspended'] };
const readAt = manual.stores?.readAt, appleAt = manual.stores?.appleReadAt ?? readAt, googleAt = manual.stores?.googleReadAt ?? readAt;
const known = (words, state) => words[state] ?? (state ? ['wait', state] : ['unknown', 'Not read']);

async function apple(a, label) {
  if (!a) return cell('off', 'No app');
  const said = manual.stores?.apple?.[a.name], url = a.id ? `https://appstoreconnect.apple.com/apps/${a.id}/distribution` : 'https://appstoreconnect.apple.com/apps';
  let live = null;
  if (a.id) for (const c of ['us', 'mx']) { const r = await get(`https://itunes.apple.com/lookup?id=${a.id}&country=${c}&t=${now.getTime()}`); try { live ??= JSON.parse(r.body).results[0] ?? null; } catch { notRead.push(`${label}: public App Store page`); } }
  let [level, word] = known(appleWords, said), detail = said ? `Apple said "${said}" on ${nice(appleAt)}.` : 'Not read yet.';
  const update = live && level === 'wait' && new Date(live.currentVersionReleaseDate) < new Date(appleAt); // live, with a newer version still in review
  if (live) { if (level !== 'fix') { level = 'ok'; word = `Live ${live.version}`; } detail = `Version ${live.version} is in the App Store since ${nice(live.currentVersionReleaseDate)}. ${detail}`; }
  else if (word === 'Live') { level = 'look'; word = 'Not in the store'; need('Look at', label, 'App Store', 'The app should be live, but the public App Store page is missing.', 'Check its availability in App Store Connect.', url); }
  if (level === 'fix') need('Fix now', label, 'App Store', 'Apple rejected the version.', "Read Apple's message in App Store Connect, correct it and send it again.", url);
  if (word.startsWith('Approved')) need('Look at', label, 'App Store', 'Apple approved the version, and it waits for you to release it.', 'Press Release in App Store Connect.', url);
  if (level === 'wait' || update) need('Waiting', label, 'App Store', update ? 'Apple is reviewing an update.' : 'Apple is reviewing the first version.', 'Nothing to do until Apple answers by email.', url);
  stores.push({ project: label, key: `${a.name} App Store`, app: a.name, store: 'App Store', level, state: word, version: live?.version ?? '', updated: live ? day(live.currentVersionReleaseDate) : '', page: live ? live.trackViewUrl.split('?')[0] : url });
  return cell(level, word, detail, live ? live.trackViewUrl.split('?')[0] : url);
}
async function google(g, label) {
  if (!g) return cell('off', 'No app');
  const said = manual.stores?.google?.[g.name], pub = `https://play.google.com/store/apps/details?id=${g.id}`, console_ = 'https://play.google.com/console';
  const r = await get(`${pub}&hl=en&gl=US`), live = r.status === 200;
  let [level, word] = known(googleWords, said), detail = said ? `Google said "${said}" on ${nice(googleAt)}.` : 'Not read yet.';
  const updated = live ? (r.body.match(/Updated on<\/div><div[^>]*>([^<]*)/) || [])[1] : null;
  if (live) { if (level !== 'fix') { level = 'ok'; word = 'Live'; } detail = `Public on Google Play${updated ? `, updated ${updated}` : ''}. ${detail}`; }
  else if (word === 'Live') { level = 'look'; word = 'Not in the store'; need('Look at', label, 'Google Play', 'The app should be live, but its public page is missing.', 'Check the release in Play Console.', console_); }
  if (level === 'fix') need('Fix now', label, 'Google Play', `Google: ${said}.`, 'Read the message in Play Console, correct it and send it again.', console_);
  if (word === 'In review') need('Waiting', label, 'Google Play', said === 'In review for production' ? 'Google is reviewing the public release.' : 'Google is reviewing the closed test.', 'Nothing to do until Google answers by email.', console_);
  stores.push({ project: label, key: `${g.name} Google Play`, app: g.name, store: 'Google Play', level, state: word, version: '', updated: updated ? day(updated + ' UTC') : '', page: live ? pub : console_ });
  return cell(level, word, detail, live ? pub : console_);
}

const billing = [];
async function repoState(label, repo, branch, { info, openPrs, runs, branches }, prsAlreadySaid = false) {
  let rep = cell('off', 'Not linked', 'Uploaded without a Git repo.');
  if (repo && (info._error || info.message)) { rep = cell('unknown', 'Not read', info.message ?? info._error); notRead.push(`${label}: GitHub`); }
  else if (repo) {
    const url = `https://github.com/${repo}`, all = runs?.workflow_runs ?? [], newest = all[0]?.conclusion === 'failure' ? await gh(`repos/${repo}/actions/runs/${all[0].id}/jobs`) : null, notes = newest?.jobs?.[0] ? await gh(`repos/${repo}/check-runs/${newest.jobs[0].id}/annotations`) : [];
    const job = newest?.jobs?.[0], blocked = (Array.isArray(notes) && notes.some((n) => /payments have failed|spending limit/i.test(n.message))) || (job?.conclusion === 'failure' && !job.runner_id && !job.steps?.length), // no machine was ever given to the job
      last = all.find((r) => r.head_branch === branch), failed = blocked || last?.conclusion === 'failure';
    const bits = [`${info.private ? 'Private' : 'Public'}, last push ${nice(info.pushed_at)}`, Array.isArray(branches) ? plural(branches.length, 'branch').replace('branchs', 'branches') : null].filter(Boolean).join(', ') + '.';
    rep = cell('ok', 'Clean', bits, url);
    if (failed) {
      if (blocked) { billing.push({ label, repo }); rep = cell('look', 'Checks blocked', `GitHub did not start the automatic checks because of a billing problem. ${bits}`, `${url}/actions`); }
      else { rep = cell('fix', 'Checks failing', `"${last.name}" failed on ${nice(last.created_at)}. ${bits}`, last.html_url); need('Fix now', label, 'Repo', `The automatic check "${last.name}" fails on ${branch}.`, 'Open the failed run on GitHub.', last.html_url); }
    }
    if (openPrs.length) {
      const old = openPrs.filter((x) => now - new Date(x.created_at) > 30 * DAY), list = openPrs.map((x) => `#${x.number} ${x.title}`).join('; ');
      if (rep.level === 'ok') rep = cell(old.length ? 'look' : 'ok', plural(openPrs.length, 'open PR'), `${list}. ${bits}`, `${url}/pulls`); else rep.detail += ` ${plural(openPrs.length, 'open PR')}: ${list}.`;
      if (old.length && !prsAlreadySaid) need('Look at', label, 'Repo', `${plural(old.length, 'pull request')} open since ${nice(old[0].created_at)}: "${old[0].title}".`, 'Merge it or close it.', old[0].html_url, day(old[0].created_at));
    }
  }
  return rep;
}

// A published app that has no site on Vercel ("apps" in projects.json).
async function appOnly(a) {
  const [info, prs, runs, branches] = await Promise.all([gh(`repos/${a.repo}`), gh(`repos/${a.repo}/pulls?state=open&per_page=50`), gh(`repos/${a.repo}/actions/runs?per_page=10`), gh(`repos/${a.repo}/branches?per_page=100`)]), branch = info.default_branch ?? 'main';
  const [head, rep, ios, android] = await Promise.all([gh(`repos/${a.repo}/commits/${branch}`), repoState(a.label, a.repo, branch, { info, openPrs: Array.isArray(prs) ? prs : [], runs, branches }), apple(a.apple, a.label), google(a.google, a.label)]);
  return { project: a.label, vercel_name: a.id, app_only: true, about: a.about, group: a.group, address: '', repo_name: a.repo, branch, commit: '', published: null, last_push: info.pushed_at ?? null, head: head.sha?.slice(0, 7) ?? '', head_message: head.commit?.message?.split('\n')[0] ?? '', errors: 'Not checked', cells: { website: cell('off', 'No website', 'This is only an app.'), deployment: cell('off', 'Not on Vercel', 'It is published in the store.'), repo: rep, domain: cell('off', 'None'), database: cell('off', 'None', a.data ?? ''), app_store: ios, google_play: android } };
}

async function project(p) {
  const c = cfg.projects[p.name] ?? { label: p.name, group: 'New', about: 'New on Vercel, no details saved yet' }, label = c.label;
  const repo = p.link?.repo ? `${p.link.org}/${p.link.repo}` : null, branch = p.link?.productionBranch, vurl = `https://vercel.com/lmbracas-projects/${p.name}`;
  const [deps, doms, info, prs, runs, head, branches] = await Promise.all([
    vc(`/v6/deployments?projectId=${p.id}&limit=10`), vc(`/v9/projects/${p.id}/domains`),
    repo && gh(`repos/${repo}`), repo && gh(`repos/${repo}/pulls?state=open&per_page=50`), repo && gh(`repos/${repo}/actions/runs?per_page=10`), repo && gh(`repos/${repo}/commits/${branch}`), repo && gh(`repos/${repo}/branches?per_page=100`)]);
  if (deps._error || doms._error) notRead.push(`${label}: Vercel`);
  const live = p.targets?.production?.readyState === 'READY' ? p.targets.production : null, sha = live?.meta?.githubCommitSha ?? null;
  const hosts = doms.domains ?? [], custom = hosts.filter((d) => !d.name.endsWith('.vercel.app'));
  const main = c.site ?? (custom.find((d) => !d.redirect) ?? hosts[0])?.name;

  // Website
  const page = main ? await get('https://' + main) : { status: 0, error: 'no address', body: '' }, siteUrl = main ? 'https://' + main : null;
  let site;
  if (page.status === 200) site = cell('ok', 'Online', `${main} answered in ${(page.ms / 1000).toFixed(1)} s.`, siteUrl);
  else if (!live) { site = cell('look', 'No live version', `${main} answers ${page.status || page.error}. Only previews were built.`, siteUrl); need('Look at', label, 'Website', 'There is no live version, so the address shows a "not found" page.', 'Publish it, or delete the project if you no longer need it.', vurl); }
  else { site = cell('fix', 'Down', `${main} answered ${page.status || page.error}.`, siteUrl); need('Fix now', label, 'Website', `The site does not open (${page.status || page.error}).`, 'Open the latest deployment in Vercel.', vurl); }
  const names = await leaks(page);
  if (names?.length) { site = cell('fix', 'Keys exposed', `Visitors can read ${names.join(', ')} in the page's code.`, siteUrl); need('Fix now', label, 'Security', `The public site shows ${names.some((n) => /DROPBOX/.test(n)) ? 'its Dropbox keys' : 'secret keys'} to anyone who opens its code.`, `Cancel the keys ${names.some((n) => /DROPBOX/.test(n)) ? 'in Dropbox' : 'where they were made'} and create new ones. Then keep the new ones on the server, or take the site down.`, names.some((n) => /DROPBOX/.test(n)) ? 'https://www.dropbox.com/developers/apps' : siteUrl); }

  const openPrs = Array.isArray(prs) ? prs : [];

  // Deployment
  let deployment; const lastProd = (deps.deployments ?? []).find((d) => d.target === 'production');
  const from = live ? `${live.meta?.githubCommitMessage?.split('\n')[0] ?? 'Uploaded without Git'}. Published ${nice(live.createdAt)}.` : '';
  if (!live) deployment = cell('look', 'Never published', lastProd ? `The last try was canceled on ${nice(lastProd.created)}.` : 'Only previews.', vurl);
  else if (lastProd?.state === 'ERROR') { deployment = cell('fix', 'Last one failed', `The older version is still up. ${from}`, vurl); need('Fix now', label, 'Deployment', 'The newest version failed to build, so the site still shows the older one.', 'Open the build log in Vercel.', vurl); }
  else if (['BUILDING', 'QUEUED', 'INITIALIZING'].includes(lastProd?.state)) deployment = cell('wait', 'Building', from, vurl);
  else if (repo && head?.sha && sha !== head.sha) deployment = live.meta?.githubCommitRef !== branch ? cell('look', 'From another branch', `Built from ${live.meta?.githubCommitRef}, not ${branch}. ${from}`, vurl) : cell('look', 'Behind the repo', `The newest commit on ${branch} is not live. ${from}`, vurl);
  else deployment = cell('ok', repo ? 'Up to date' : 'Published', from, vurl);
  if (deployment.word === 'Behind the repo') need('Look at', label, 'Deployment', 'The newest commit is not live yet.', 'Check why Vercel did not publish it.', vurl);
  if (deployment.word === 'From another branch') need('Look at', label, 'Deployment', `The live site is built from the branch ${live.meta?.githubCommitRef}, not ${branch}.`, openPrs.length ? `Merge the pull request "${openPrs[0].title}", open since ${nice(openPrs[0].created_at)}, so ${branch} holds the work.` : `Bring that work into ${branch}.`, `https://github.com/${repo}/pulls`);

  const rep = await repoState(label, repo, branch, { info, openPrs, runs, branches }, deployment.word === 'From another branch');

  // Domain
  let domain = cell('off', 'Vercel address', main ?? '', siteUrl); const roots = [...new Set(custom.map((d) => d.name.split('.').slice(-2).join('.')))];
  if (roots.length) {
    const found = await Promise.all(roots.map(async (root) => { const host = custom.find((d) => d.name === root || d.name.endsWith('.' + root)).name; const [ends, safe] = await Promise.all([registration(root), cert(host)]); return { root, ends, safe }; }));
    for (const f of found) {
      const left = f.ends && f.ends !== 'gone' ? Math.floor((new Date(f.ends) - now) / DAY) : null;
      renewals.push({ domain: f.root, project: label, ends: f.ends === 'gone' ? 'Not registered' : f.ends ? day(f.ends) : 'Not read', days_left: left, certificate: f.safe ? day(f.safe) : 'None', level: f.ends === 'gone' ? 'fix' : left === null ? 'unknown' : left < 14 ? 'fix' : left < 45 ? 'look' : 'ok' });
    }
    const gone = found.filter((f) => f.ends === 'gone'), soon = renewals.filter((r) => r.project === label && r.days_left !== null && r.days_left < 45), noCert = found.filter((f) => f.ends !== 'gone' && (!f.safe || new Date(f.safe) - now < 7 * DAY));
    const first = found.filter((f) => f.ends && f.ends !== 'gone').sort((a, b) => a.ends.localeCompare(b.ends))[0];
    if (gone.length) { domain = cell('fix', 'Expired', `${gone[0].root} is no longer registered. The site still opens at ${main}.`, `https://${main}`); need('Fix now', label, 'Domain', `${gone[0].root} is no longer registered, so the address is dead and anyone can buy it.`, `Buy it again if you want it, or remove it from the Vercel project. The site still opens at ${main}.`, vurl + '/settings/domains'); }
    else if (soon.length) { domain = cell(soon[0].days_left < 14 ? 'fix' : 'look', `${soon[0].days_left} days left`, `${soon[0].domain} ends on ${nice(soon[0].ends)}.`, siteUrl); need(soon[0].days_left < 14 ? 'Fix now' : 'Look at', label, 'Domain', `${soon[0].domain} ends in ${plural(soon[0].days_left, 'day')}.`, 'Renew it at GoDaddy.', 'https://dcc.godaddy.com/control/portfolio'); }
    else if (noCert.length) { domain = cell('look', 'Certificate problem', `The secure certificate of ${noCert[0].root} is missing or about to end.`, siteUrl); need('Look at', label, 'Domain', `The secure certificate of ${noCert[0].root} is missing or ends this week.`, 'Open the domain in Vercel and refresh it.', vurl + '/settings/domains'); }
    else if (first) domain = cell('ok', 'Working', `${roots.join(' and ')}. ${first.root} is paid until ${nice(first.ends)}.`, siteUrl);
    else { domain = cell('unknown', 'Date not read', roots.join(' and '), siteUrl); notRead.push(`${label}: domain date`); }
  }

  // Errors on the live site, read by Claude from Vercel. Errors from before the live version are done with.
  const errs = (manual.errors?.projects?.[p.name] ?? []).filter((e) => !live || new Date(e.last) > live.createdAt);
  for (const e of errs) if (e.users >= 5 || e.count >= 20) { if (site.level === 'ok') site = cell('look', 'Online, errors', `${e.what} (${plural(e.count, 'time')}). ${site.detail}`, siteUrl); need('Look at', label, 'Website', `${e.what}: ${plural(e.count, 'time')} for ${plural(e.users, 'visitor')}.`, 'Ask Claude to look at this error.', vurl + '/logs', day(e.last)); }
  const [db, ios, android] = await Promise.all([database(c.db, label, !!live), apple(c.apple, label), google(c.google, label)]);
  return { project: label, vercel_name: p.name, about: c.about, group: c.group, address: main ?? '', repo_name: repo ?? '', branch: branch ?? '', commit: sha?.slice(0, 7) ?? '', published: live ? new Date(live.createdAt).toISOString() : null, last_push: info?.pushed_at ?? null, head: head?.sha?.slice(0, 7) ?? '', head_message: head?.commit?.message?.split('\n')[0] ?? '', errors: errs.length ? errs.map((e) => `${e.what} (${e.count})`).join('; ') : manual.errors?.projects?.[p.name] ? 'None' : 'Not checked', cells: { website: site, deployment, repo: rep, domain, database: db, app_store: ios, google_play: android } };
}

const { projects: list, _error } = await vc('/v9/projects?limit=100');
if (!list) { console.error('STOP: Vercel could not be read, so status.json was left as it was.', _error); process.exit(1); }
const who = await gh('user'); if (!who.login) { console.error('STOP: GitHub could not be read, so status.json was left as it was.', who._error ?? who.message); process.exit(1); }
const rows = [], queue = list.filter((p) => !ignored.has(p.name)); await Promise.all(Array.from({ length: 5 }, async () => { while (queue.length) rows.push(await project(queue.shift())); }).concat((cfg.apps ?? []).map(async (a) => rows.push(await appOnly(a)))));
const groups = ['New', 'Products', 'Personal', 'Tests and older'], order = [...Object.values(cfg.projects), ...(cfg.apps ?? [])].map((c) => c.label);
rows.sort((a, b) => groups.indexOf(a.group) - groups.indexOf(b.group) || order.indexOf(a.project) - order.indexOf(b.project));
if (billing.length) need('Look at', billing.sort((a, b) => order.indexOf(a.label) - order.indexOf(b.label)).filter((b, i, all) => all.findIndex((x) => x.repo === b.repo) === i).map((b) => b.label).join(' and '), 'Repo', 'GitHub does not run your automatic checks: a payment failed or the spending limit was reached.', 'Open Billing and plans in your GitHub settings.', 'https://github.com/settings/billing');
for (const n of cfg.notes) need(n.group, n.project, n.area, n.problem, n.action, n.url ?? null, n.since ?? null);
const rank = ['Fix now', 'Look at', 'Waiting'], place = (a) => { const i = order.indexOf(a.project); return i < 0 ? 50 : i; };
attention.sort((a, b) => rank.indexOf(a.group) - rank.indexOf(b.group) || place(a) - place(b));
attention.forEach((a, i) => (a.key = i + 1));
renewals.sort((a, b) => (a.days_left ?? -1) - (b.days_left ?? -1));
stores.sort((a, b) => place(a) - place(b) || a.store.localeCompare(b.store));

// What is different from the last check
const areas = { website: 'Website', deployment: 'Deployment', repo: 'Repo', domain: 'Domain', database: 'Database', app_store: 'App Store', google_play: 'Google Play' };
const goodness = { fix: 0, look: 1, unknown: 2, wait: 3, off: 3, ok: 4 }, fresh = [];
if (before) for (const r of rows) {
  const old = before.projects.find((x) => x.vercel_name === r.vercel_name), at = now.toISOString();
  if (!old) { if (!r.app_only) fresh.push({ at, project: r.project, area: 'Project', change: 'New project on Vercel.', direction: 'new' }); continue; }
  if (r.commit && old.commit !== r.commit) fresh.push({ at, project: r.project, area: 'Deployment', change: `New version live: ${r.cells.deployment.detail}`, direction: 'new' });
  else if (r.head && old.head !== r.head) fresh.push({ at, project: r.project, area: 'Repo', change: `New commit: ${r.head_message}`, direction: 'new' });
  for (const [k, name] of Object.entries(areas)) { const a = old.cells[k], b = r.cells[k]; if (a.word !== b.word && !/days left/.test(a.word + b.word)) fresh.push({ at, project: r.project, area: name, change: `${a.word} → ${b.word}`, direction: goodness[b.level] > goodness[a.level] ? 'better' : goodness[b.level] < goodness[a.level] ? 'worse' : 'new' }); }
}
if (before) for (const o of before.projects) if (!o.app_only && !rows.some((r) => r.vercel_name === o.vercel_name)) fresh.push({ at: now.toISOString(), project: o.project, area: 'Project', change: 'No longer on Vercel.', direction: 'new' });
const changes = [...fresh, ...(before?.changes ?? [])].slice(0, 40).map((c, i) => ({ ...c, key: i + 1 }));
const count = (g) => attention.filter((a) => a.group === g).length;
const status = { checkedAt: now.toISOString(), previousCheck: before?.checkedAt ?? null, storesReadAt: [appleAt, googleAt].filter(Boolean).sort()[0] ?? null, errorsReadAt: manual.errors?.readAt ?? null, summary: [{ total: rows.filter((r) => !r.app_only).length, online: rows.filter((r) => /Online|Keys exposed/.test(r.cells.website.word)).length, fix: count('Fix now'), look: count('Look at'), waiting: count('Waiting'), new_changes: fresh.length }], projects: rows, attention, renewals, stores, changes, notRead: [...new Set(notRead)] };
fs.writeFileSync('status.json', JSON.stringify(status, null, 1));

const s = status.summary[0];
console.log(`${s.online} of ${s.total} sites online. Fix now ${s.fix}, look at ${s.look}, waiting ${s.waiting}. New since last check: ${fresh.length}.`);
for (const a of attention) console.log(`[${a.group}] ${a.project} / ${a.area}: ${a.problem} -> ${a.action}`);
console.log('\nChanged:', fresh.length ? '' : 'nothing'); for (const c of fresh) console.log(`- ${c.project} / ${c.area}: ${c.change} (${c.direction})`);
console.log('\nProjects:'); for (const r of rows) console.log(`- ${r.project}: ` + Object.entries(r.cells).map(([k, v]) => `${areas[k]}=${v.word}`).join(', '));
if (status.notRead.length) console.log('\nCould not read:', status.notRead.join('; '));
