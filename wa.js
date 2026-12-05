// WhatsApp část bota (neoficiální knihovna whatsapp-web.js).
//
// Použití:
//   node wa.js pair                 – první propojení účtu bota (párovací kód místo QR)
//   node wa.js send "text"          – pošle zprávu do skupiny
//   node wa.js poll "otázka"        – založí anketu ANO / NE
//   node wa.js votes "otázka"       – vypíše JSON {"yes":n,"no":m,"yesNames":[...]}
//
// Nastavení přes proměnné prostředí (.env načte hamr_bot.py, nebo export ručně):
//   WA_GROUP   – přesný název WhatsApp skupiny
//   WA_PHONE   – číslo bota ve formátu 420xxxxxxxxx (jen pro "pair")
//
// Přihlášení se ukládá do složky .wwebjs_auth (NIKOMU neposílat, nenahrávat veřejně).

const fs = require("fs");
const path = require("path");
const { Client, LocalAuth, Poll } = require("whatsapp-web.js");

// jednoduché načtení .env
const envPath = path.join(__dirname, ".env");
if (fs.existsSync(envPath)) {
  for (const line of fs.readFileSync(envPath, "utf8").split(/\r?\n/)) {
    const m = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*)\s*$/);
    if (m && !process.env[m[1]]) process.env[m[1]] = m[2].replace(/^['"]|['"]$/g, "");
  }
}

const [cmd, arg] = process.argv.slice(2);
const GROUP = process.env.WA_GROUP;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const opts = {
  authStrategy: new LocalAuth({ dataPath: path.join(__dirname, ".wwebjs_auth") }),
  authTimeoutMs: 180000, userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36", puppeteer: { headless: true, args: ["--no-sandbox", "--disable-setuid-sandbox"] },
};
if (cmd === "pair") {
  if (!process.env.WA_PHONE) {
    console.error("Chybí WA_PHONE (např. 420777123456)");
    process.exit(2);
  }
  fs.rmSync(path.join(__dirname, ".wwebjs_auth"), { recursive: true, force: true }); opts.pairWithPhoneNumber = { phoneNumber: process.env.WA_PHONE, showNotification: true };
}
const client = new Client(opts);

const fail = (msg) => {
  console.error(msg);
  client.destroy().finally(() => process.exit(1));
};
setTimeout(() => fail("Časový limit – WhatsApp se nepřipojil."), 15 * 60 * 1000);

client.on("code", (code) => {
  console.log("\n==============================");
  console.log(` PÁROVACÍ KÓD: ${code}`);
  console.log("==============================");
  console.log("V telefonu s číslem bota: WhatsApp → Propojená zařízení → Propojit zařízení →");
  console.log("„Propojit pomocí telefonního čísla“ a zadej kód.\n");
});
client.on("qr", () => {
  if (cmd !== "pair") fail("WhatsApp není propojený – spusť nejdřív: node wa.js pair");
});
client.on("auth_failure", (m) => fail("Přihlášení do WhatsAppu selhalo: " + m));

async function findGroup() {
  if (!GROUP) throw new Error("Chybí WA_GROUP (název skupiny)");
  const chats = await client.getChats();
  const g = chats.find((c) => c.isGroup && c.name.trim() === GROUP.trim());
  if (!g) throw new Error(`Skupina „${GROUP}“ nenalezena – je bot členem? Skupiny: ` +
    chats.filter((c) => c.isGroup).map((c) => c.name).join(", "));
  return g;
}

async function findPoll(chat, question) {
  const msgs = await chat.fetchMessages({ limit: 200 });
  const polls = msgs.filter((m) => m.type === "poll_creation" && m.fromMe &&
    (m.pollName || m.body || "").trim() === question.trim());
  return polls.pop();
}

client.on("ready", async () => {
  try {
    if (cmd === "pair") {
      console.log("Propojeno. Session je uložená, bota teď přidej do skupiny.");
      await sleep(5000);
    } else if (cmd === "send") {
      const g = await findGroup();
      await g.sendMessage(arg);
      console.log("Odesláno.");
    } else if (cmd === "poll") {
      const g = await findGroup();
      await g.sendMessage(new Poll(arg, ["ANO", "NE"], { allowMultipleAnswers: false }));
      console.log("Anketa založena.");
    } else if (cmd === "votes") {
      // dát čas, aby dorazily hlasy, které přišly, když byl bot offline
      await sleep(Number(process.env.WA_SYNC_SECONDS || 30) * 1000);
      const g = await findGroup();
      const poll = await findPoll(g, arg);
      if (!poll) throw new Error(`Anketa „${arg}“ nenalezena`);
      const votes = await poll.getPollVotes();
      const yesNames = [], noNames = [];
      for (const v of votes) {
        const opt = (v.selectedOptions || [])[0];
        if (!opt) continue; // hlas vzatý zpět
        let name = v.voter;
        try {
          const c = await client.getContactById(v.voter);
          name = c.pushname || c.name || c.number || v.voter;
        } catch (_) {}
        (opt.name === "ANO" ? yesNames : noNames).push(name);
      }
      console.log(JSON.stringify({ yes: yesNames.length, no: noNames.length, yesNames, noNames }));
    } else {
      throw new Error("Neznámý příkaz: " + cmd);
    }
    await sleep(3000); // ať se zpráva stihne odeslat
    await client.destroy();
    process.exit(0);
  } catch (e) {
    fail(String(e && e.message ? e.message : e));
  }
});

client.initialize();
