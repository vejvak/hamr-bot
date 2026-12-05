// WhatsApp část bota – knihovna Baileys (přímé spojení, bez prohlížeče).
//
//   node wa.js pair            – propojení účtu bota (párovací kód)
//   node wa.js send "text"     – zpráva do skupiny
//   node wa.js poll "otázka"   – anketa ANO / NE
//   node wa.js votes "otázka"  – JSON {"yes":n,"no":m,"yesNames":[...],"noNames":[...]}
//
// Proměnné: WA_GROUP (přesný název skupiny), WA_PHONE (420xxxxxxxxx, jen pro pair)
// Přihlášení + uložené ankety/hlasy jsou ve složce .wwebjs_auth (cachuje ji GitHub).

const fs = require("fs");
const path = require("path");

const envPath = path.join(__dirname, ".env");
if (fs.existsSync(envPath)) {
  for (const line of fs.readFileSync(envPath, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^['"]|['"]$/g, "");
  }
}

const [cmd, arg] = process.argv.slice(2);
const GROUP = (process.env.WA_GROUP || "").trim();
const AUTH = path.join(__dirname, ".wwebjs_auth");
const STORE = path.join(AUTH, "polls.json");
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

let B; // modul baileys
const loadStore = () => {
  try { return JSON.parse(fs.readFileSync(STORE, "utf8"), B.BufferJSON.reviver); }
  catch { return { polls: {}, updates: {}, names: {} }; }
};
const saveStore = (s) => {
  fs.mkdirSync(AUTH, { recursive: true });
  fs.writeFileSync(STORE, JSON.stringify(s, B.BufferJSON.replacer));
};

function die(msg) { console.error(msg); process.exit(1); }
setTimeout(() => die("Časový limit – WhatsApp se nepřipojil."), 15 * 60 * 1000);

async function connect({ pairing }) {
  const { state, saveCreds } = await B.useMultiFileAuthState(AUTH);
  if (!pairing && !state.creds.registered)
    die("WhatsApp není propojený – spusť nejdřív propojení (node wa.js pair).");
  const store = loadStore();
  const logger = require("pino")({ level: "silent" });
  let version;
  try { ({ version } = await B.fetchLatestBaileysVersion()); } catch (_) {}

  return new Promise((resolve) => {
    const start = () => {
      const sock = B.default({
        auth: state, logger, version,
        printQRInTerminal: false,
        browser: B.Browsers ? B.Browsers.ubuntu("Chrome") : undefined,
        markOnlineOnConnect: false,
        syncFullHistory: false,
        getMessage: async (key) => store.polls[key.id]?.message,
      });
      sock.ev.on("creds.update", saveCreds);

      // jména hlasujících (pushName) a hlasy v anketách
      sock.ev.on("messages.upsert", ({ messages }) => {
        for (const m of messages) {
          if (m.message?.pollUpdateMessage && m.pushName) {
            const who = m.key.participant || m.key.remoteJid;
            store.names[who] = m.pushName; saveStore(store);
          }
        }
      });
      sock.ev.on("messages.update", (updates) => {
        for (const { key, update } of updates) {
          if (update.pollUpdates && store.polls[key.id]) {
            store.updates[key.id] = (store.updates[key.id] || []).concat(update.pollUpdates);
            saveStore(store);
          }
        }
      });

      let asked = false;
      sock.ev.on("connection.update", async (u) => {
        const { connection, lastDisconnect } = u;
        if (pairing && !asked && !sock.authState.creds.registered && (connection === "connecting" || u.qr)) {
          asked = true;
          await sleep(2000);
          const phone = (process.env.WA_PHONE || "").replace(/\D/g, "");
          if (!phone) die("Chybí WA_PHONE (např. 420777123456)");
          const code = await sock.requestPairingCode(phone);
          console.log("\n==============================");
          console.log(` PÁROVACÍ KÓD: ${code}`);
          console.log("==============================");
          console.log("Telefon bota: WhatsApp → Propojená zařízení → Propojit zařízení →");
          console.log("„Propojit pomocí telefonního čísla“ a zadej kód.\n");
        }
        if (connection === "open") resolve({ sock, store });
        if (connection === "close") {
          const code = lastDisconnect?.error?.output?.statusCode;
          if (code === B.DisconnectReason.loggedOut) die("WhatsApp odhlásil bota – je potřeba znovu propojit.");
          console.log(`Spojení přerušeno (${code}), připojuji znovu…`);
          setTimeout(start, 2000); // mj. povinný restart po spárování (515)
        }
      });
    };
    start();
  });
}

async function findGroup(sock) {
  if (!GROUP) die("Chybí WA_GROUP (název skupiny)");
  const groups = Object.values(await sock.groupFetchAllParticipating());
  const g = groups.find((x) => (x.subject || "").trim() === GROUP);
  if (!g) die(`Skupina „${GROUP}“ nenalezena. Bot je ve skupinách: ` + groups.map((x) => x.subject).join(", "));
  return g.id;
}

(async () => {
  try {
    B = require("@whiskeysockets/baileys");
  } catch (e) {
    die("Chybí knihovna Baileys (npm install).");
  }
  if (cmd === "pair") fs.rmSync(AUTH, { recursive: true, force: true }); // párovat načisto

  const { sock, store } = await connect({ pairing: cmd === "pair" });

  if (cmd === "pair") {
    console.log("Propojeno ✅ – čekám na dokončení synchronizace…");
    await sleep(20000);
  } else if (cmd === "send") {
    const jid = await findGroup(sock);
    await sock.sendMessage(jid, { text: arg });
    console.log("Odesláno.");
  } else if (cmd === "poll") {
    const jid = await findGroup(sock);
    const sent = await sock.sendMessage(jid, { poll: { name: arg, values: ["ANO", "NE"], selectableCount: 1 } });
    store.polls[sent.key.id] = { question: arg, key: sent.key, message: sent.message, at: Date.now() };
    saveStore(store);
    console.log("Anketa založena.");
  } else if (cmd === "votes") {
    // počkat, až dorazí hlasy, které přišly, když byl bot offline
    await sleep(Number(process.env.WA_SYNC_SECONDS || 45) * 1000);
    const s = loadStore();
    const entry = Object.entries(s.polls).filter(([, p]) => p.question === arg)
      .sort((a, b) => b[1].at - a[1].at)[0];
    if (!entry) die(`Anketa „${arg}“ nenalezena (zakládal ji tento bot?).`);
    const [id, poll] = entry;
    const ups = (s.updates[id] || []).slice()
      .sort((a, b) => Number(a.senderTimestampMs || 0) - Number(b.senderTimestampMs || 0));
    const agg = B.getAggregateVotesInPollMessage({ message: poll.message, pollUpdates: ups });
    const nm = (j) => s.names[j] || ("+" + String(j).split("@")[0].split(":")[0]);
    const yes = (agg.find((o) => o.name === "ANO")?.voters || []).map(nm);
    const no = (agg.find((o) => o.name === "NE")?.voters || []).map(nm);
    console.log(JSON.stringify({ yes: yes.length, no: no.length, yesNames: yes, noNames: no }));
  } else {
    die("Neznámý příkaz: " + cmd);
  }
  await sleep(3000);
  try { sock.end(undefined); } catch (_) {}
  process.exit(0);
})().catch((e) => die(String(e && e.message ? e.message : e)));
