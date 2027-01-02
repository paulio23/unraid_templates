'use strict';
// Runs the HandBrake Web server and worker together. If either stops, the container stops.
const fs = require('fs');
const path = require('path');
const { spawn } = require('child_process');

const uid = Number(process.env.PUID || 99);
const gid = Number(process.env.PGID || 100);

function own(target) {
	fs.lchownSync(target, uid, gid);
	if (fs.lstatSync(target).isDirectory()) {
		for (const name of fs.readdirSync(target)) own(path.join(target, name));
	}
}

for (const dir of ['/data', '/tmp/handbrake-web']) {
	fs.mkdirSync(dir, { recursive: true });
	own(dir);
}

// Join the groups that own the Intel GPU devices.
const groups = new Set([gid]);
try {
	for (const name of fs.readdirSync('/dev/dri')) {
		const info = fs.statSync(path.join('/dev/dri', name));
		if (info.isCharacterDevice()) groups.add(info.gid);
	}
} catch {
	console.log('[launcher] No /dev/dri, so Intel Quick Sync is not available.');
}
process.setgroups([...groups]);
process.setgid(gid);
process.setuid(uid);

const children = [];
let stopping = false;

function stop(code) {
	if (stopping) return;
	stopping = true;
	process.exitCode = code;
	for (const child of children) child.kill('SIGTERM');
	setTimeout(() => process.exit(code), 8000).unref();
}

function start(name, env) {
	const child = spawn(process.execPath, [`/handbrake-web/${name}/${name}.js`], {
		cwd: `/handbrake-web/${name}`,
		env: { ...process.env, HANDBRAKE_MODE: name, ...env },
		stdio: 'inherit',
	});
	child.on('error', (error) => {
		console.error(`[launcher] Could not start the ${name}: ${error.message}`);
		stop(1);
	});
	child.on('exit', (code, signal) => {
		if (!stopping) console.error(`[launcher] The ${name} stopped (${signal || code}).`);
		stop(1);
	});
	children.push(child);
}

process.on('SIGTERM', () => stop(0));
process.on('SIGINT', () => stop(0));

start('server', { NODE_ENV: 'production', DATA_PATH: '/data' });
start('worker', { DATA_PATH: '/tmp/handbrake-web', SERVER_URL: 'localhost', SERVER_PORT: '9999' });
