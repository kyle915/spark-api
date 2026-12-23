// Runs one of scripts/*_sheet_event_confirmations.gs with Google's services
// stubbed. Reads a job as JSON on stdin and prints what the script did:
// requests sent, log lines, toasts, and the script properties left behind.
//
//   { script, sheetId, props, replies: [{ code, body } | { fail }], run: [name] }
//
// "send", "resend" and "cancel" tick that checkbox on row 2, as a person would.
const crypto = require('crypto');
const fs = require('fs');
const vm = require('vm');

const job = JSON.parse(fs.readFileSync(0, 'utf8'));
const props = { ...job.props };
const replies = [...(job.replies || [])];
const out = { requests: [], logs: [], toasts: [], errors: [], props };

const HEADERS = [
  'Date', 'BA Name', 'Email',
  'Send Confirmation', 'Cancel Confirmation', 'Resend Confirmation',
];
const ROW = ['10/3/2026', 'Test BA', 'ba@example.test', true, false, false];

const book = { getId: () => job.sheetId, toast: (text) => out.toasts.push(text) };
const sheet = {
  getParent: () => book,
  // The Long Drink tab; the other scripts do not look at the tab id here.
  getSheetId: () => 1367810944,
  getLastColumn: () => HEADERS.length,
  getRange: (row, _col, _rows, width) => ({
    getValues: () => [
      Array.from({ length: width }, (_, i) => (row === 1 ? HEADERS : ROW)[i] ?? ''),
    ],
  }),
};

const sandbox = {
  SpreadsheetApp: { getActive: () => book },
  Session: { getScriptTimeZone: () => 'America/New_York' },
  Logger: {
    log: (text, ...rest) =>
      out.logs.push(rest.reduce((line, v) => line.replace('%s', v), String(text))),
  },
  PropertiesService: {
    getScriptProperties: () => ({
      getProperty: (name) => (name in props ? props[name] : null),
      setProperty: (name, value) => { props[name] = value; },
      deleteProperty: (name) => { delete props[name]; },
    }),
  },
  Utilities: {
    DigestAlgorithm: { SHA_256: 'sha256' },
    Charset: { UTF_8: 'utf8' },
    getUuid: () => crypto.randomUUID(),
    // Apps Script returns signed bytes.
    computeDigest: (algorithm, text, charset) => [
      ...new Int8Array(crypto.createHash(algorithm).update(text, charset).digest()),
    ],
  },
  UrlFetchApp: {
    fetch: (url, options) => {
      out.requests.push({ url, headers: { ...options.headers }, body: options.payload });
      const reply = replies.shift();
      if (!reply) throw new Error('more requests than expected');
      if (reply.fail) throw new Error(reply.fail);
      return { getResponseCode: () => reply.code, getContentText: () => reply.body };
    },
  },
};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync(job.script, 'utf8'), sandbox);

const COLUMN = { send: 4, cancel: 5, resend: 6 };
for (const name of job.run) {
  try {
    if (name in COLUMN) {
      sandbox.onConfirmationEdit({
        value: 'TRUE',
        range: {
          getSheet: () => sheet,
          getRow: () => 2,
          getNumRows: () => 1,
          getNumColumns: () => 1,
          getColumn: () => COLUMN[name],
          setValue: () => {},
        },
      });
    } else {
      sandbox[name]();
    }
  } catch (err) {
    out.errors.push(String(err.message));
  }
}
process.stdout.write(JSON.stringify(out));
