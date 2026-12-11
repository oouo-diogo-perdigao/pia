import test from "node:test";
import assert from "node:assert/strict";
import {
  buildCampaignsList,
  buildParticipantsList,
  buildSettingsDraft,
  campaignsListToObject,
  formatMegabytesHelp,
  formatMinutesHelp,
  formatSessionCode,
  mergeProcessedSessions,
  normalizeDecimalInput,
  participantsToConfig,
  processedHistoryResult,
  publicationUrl,
  validateCampaigns,
  validateParticipants,
  validateSettingsDraft,
} from "./podcast-helpers.js";

test("formata o código apenas com temporada e episódio válidos", () => {
  assert.equal(formatSessionCode("02", 7), "S02E07");
  assert.equal(formatSessionCode(1, 105), "S01E105");
  assert.equal(formatSessionCode(1, null), "");
  assert.equal(formatSessionCode(-1, 2), "");
});

test("aceita URLs de publicação HTTP e HTTPS sem credenciais", () => {
  assert.equal(
    publicationUrl(" http://example.test/episódio 2.mp3 "),
    "http://example.test/epis%C3%B3dio%202.mp3",
  );
  for (const url of [
    "javascript:alert(1)",
    "data:text/html,content",
    "file:///tmp/podcast.mp3",
    "//example.test/podcast.mp3",
    "https://",
    "https://user:password@example.test/",
  ]) {
    assert.equal(publicationUrl(url), "");
  }
});

test("mescla eventos locais e histórico por ID, MP3 ou dados do episódio", () => {
  const mp3 = "https://example.test/sessao.mp3";
  const episode = {
    title: "A Taverna",
    campaign: "Eldoria",
    season: 1,
    episode: 2,
  };
  const items = mergeProcessedSessions(
    [
      {
        id: "srv",
        title: "A Taverna",
        source: "server",
        publishedAt: "2026-11-28",
        links: { MP3: mp3 },
      },
      {
        id: "later",
        title: "Mais recente",
        source: "server",
        publishedAt: "2026-11-29",
      },
      {
        id: "srv",
        ...episode,
        source: "server",
        publishedAt: "2026-11-27",
        destination: "bucket/eldoria",
        links: { RSS: "https://example.test/rss" },
      },
    ],
    [
      {
        id: "local",
        title: "Mesma gravação",
        publishedAt: "2026-11-26",
        links: {
          MP3: mp3,
          "Transcrição TXT": "https://example.test/transcript",
        },
      },
      {
        id: "before",
        ...episode,
        title: "a taverna",
        season: "01",
        publishedAt: "2026-11-25",
        links: { Resumo: "javascript:alert(1)" },
      },
      { id: "no-date", title: "Sem data" },
    ],
  );
  assert.deepEqual(
    items.map(({ id }) => id),
    ["later", "srv", "no-date"],
  );
  assert.equal(items[1].source, "server");
  assert.equal(items[1].destination, "bucket/eldoria");
  assert.deepEqual(Object.keys(items[1].links).sort(), [
    "MP3",
    "RSS",
    "Transcrição TXT",
  ]);
});

const emptyHistory = { localSessions: [], serverSessions: [], serverScope: "" };
const craigSession = {
  id: "local",
  title: "Processada pelo Craig",
  source: "local",
};
const serverSession = {
  id: "server",
  title: "Dados da conta A",
  source: "server",
};

function historyResponse(overrides = {}) {
  return { local_sessions: [], server_sessions: [], ...overrides };
}

test("distingue vazio, falha inicial, erro da API local e falha parcial", () => {
  assert.deepEqual(processedHistoryResult(emptyHistory, historyResponse()), {
    ...emptyHistory,
    error: "",
  });
  assert.equal(
    processedHistoryResult(emptyHistory, undefined).error,
    "initial",
  );
  assert.equal(
    processedHistoryResult(
      emptyHistory,
      historyResponse({ server_error: "offline" }),
    ).error,
    "initial",
  );
  const previous = {
    localSessions: [craigSession],
    serverSessions: [serverSession],
    serverScope: "a",
  };
  assert.deepEqual(processedHistoryResult(previous, undefined), {
    ...emptyHistory,
    localSessions: [craigSession],
    error: "refresh",
  });
  const localFailure = processedHistoryResult(
    previous,
    historyResponse({
      server_sessions: [serverSession],
      server_connected: true,
      server_scope: "a",
      local_error: "indisponível",
    }),
  );
  assert.deepEqual(localFailure, { ...previous, error: "partial" });
});

test("retém e identifica dados da mesma conta em falha temporária mesmo sem sessões Craig", () => {
  const loaded = processedHistoryResult(
    emptyHistory,
    historyResponse({
      server_sessions: [serverSession],
      server_connected: true,
      server_scope: "a",
    }),
  );
  const offline = processedHistoryResult(
    loaded,
    historyResponse({
      server_scope: "a",
      server_retryable: true,
      server_error: "offline",
    }),
  );
  assert.equal(offline.error, "refresh");
  assert.deepEqual(offline.serverSessions, [serverSession]);

  const newest = { ...serverSession, id: "novo" };
  const recovered = processedHistoryResult(
    offline,
    historyResponse({
      server_sessions: [newest],
      server_connected: true,
      server_scope: "a",
    }),
  );
  assert.equal(recovered.error, "");
  assert.deepEqual(recovered.serverSessions, [newest]);
});

test("descarta dados da conta anterior em troca, desconexão e recusa de pareamento", () => {
  const previous = {
    localSessions: [craigSession],
    serverSessions: [serverSession],
    serverScope: "a",
  };
  // A resposta mesclada pode conter links da conta mesmo em um item de origem local.
  const localWithRemoteLink = {
    ...craigSession,
    links: { RSS: "https://example.test/privado" },
  };
  for (const snapshot of [
    { server_scope: "b", server_retryable: true, server_error: "offline" },
    { server_scope: "", server_error: "pareamento recusado" },
    { server_scope: "" },
    {
      server_scope: "a",
      server_retryable: false,
      server_error: "indisponível",
    },
  ]) {
    const result = processedHistoryResult(
      previous,
      historyResponse({
        ...snapshot,
        sessions: [localWithRemoteLink],
        local_error: "indisponível",
      }),
    );
    assert.deepEqual(result.localSessions, [craigSession]);
    assert.deepEqual(result.serverSessions, []);
    assert.equal(result.error, "partial");
  }

  const newAccount = { ...serverSession, id: "b", title: "Dados da conta B" };
  const switched = processedHistoryResult(
    previous,
    historyResponse({
      server_sessions: [newAccount],
      server_scope: "b",
      server_connected: true,
    }),
  );
  assert.deepEqual(switched.serverSessions, [newAccount]);
  assert.equal(switched.error, "");
});

test("normalizeDecimalInput accepts comma or dot without rounding", () => {
  assert.deepEqual(normalizeDecimalInput("0,005"), {
    ok: true,
    value: 0.005,
    text: "0.005",
  });
  assert.deepEqual(normalizeDecimalInput(" -16.5 "), {
    ok: true,
    value: -16.5,
    text: "-16.5",
  });
  assert.equal(normalizeDecimalInput("abc").ok, false);
});

test("buildParticipantsList preserves people present only in discord_users", () => {
  const list = buildParticipantsList(
    { oouo01: "Dota", dotinha: "Dota" },
    { Dota: "111222", Mestre: "333444" },
  );
  assert.equal(list.length, 2);
  assert.deepEqual(list[0].handles, ["oouo01", "dotinha"]);
  assert.equal(list[0].discordId, "111222");
  assert.equal(list[1].realName, "Mestre");
  assert.deepEqual(list[1].handles, []);
  assert.equal(list[1].discordId, "333444");

  const rebuilt = participantsToConfig(list);
  assert.deepEqual(rebuilt.nomes_reais, { oouo01: "Dota", dotinha: "Dota" });
  assert.deepEqual(rebuilt.discord_users, { Dota: "111222", Mestre: "333444" });
});

test("validateParticipants detects duplicate Discord handle and non-numeric ID", () => {
  const res = validateParticipants([
    { realName: "Dota", handles: ["oouo01"], discordId: "123" },
    { realName: "Caio", handles: ["oouo01"], discordId: "abc" },
  ]);
  assert.equal(res.ok, false);
  assert.equal(
    res.fieldErrors["participant-handles-1"],
    "Este usuário já está ligado a Dota.",
  );
  assert.equal(
    res.fieldErrors["participant-id-1"],
    "O ID do Discord tem só números. Deixe em branco se não quiser menções.",
  );
});

test("campaignsListToObject preserves extra unknown keys", () => {
  const list = buildCampaignsList({
    Dota: {
      Campanha: "Domingos",
      rss_key: "campaigns/Domingos/rss.xml",
      players: { Caio: "Destino" },
      custom_flag: "keep-me",
    },
  });
  const obj = campaignsListToObject(list);
  assert.equal(obj.Dota.custom_flag, "keep-me");
  assert.deepEqual(obj.Dota.players, { Caio: "Destino" });
});

test("validateCampaigns checks rss_key suffix, duplicate folders, and players", () => {
  const res = validateCampaigns([
    {
      narrator: "Dota",
      Campanha: "A",
      rss_key: "campaigns/Shared/rss.xml",
      link: "ftp://invalid",
      playersList: [],
    },
    {
      narrator: "Caio",
      Campanha: "B",
      rss_key: "campaigns/Shared/rss.xml",
      link: "",
      playersList: [{ player: "Dota", character: "" }],
    },
  ]);
  assert.equal(res.ok, false);
  assert.equal(
    res.fieldErrors["campaign-link-0"],
    "Informe um endereço que comece com https:// ou http://.",
  );
  assert.equal(
    res.fieldErrors["campaign-players-0"],
    "Adicione pelo menos um jogador e o personagem dele.",
  );
  assert.equal(
    res.fieldErrors["campaign-rss-1"],
    'Outra campanha já usa a pasta "campaigns/Shared".',
  );
  assert.equal(
    res.fieldErrors["campaign-character-1-0"],
    "Informe o personagem de Dota.",
  );
});

test("validateSettingsDraft validates ranges and formats in PT-BR", () => {
  const draft = buildSettingsDraft({
    app_settings: {
      POLL_INTERVAL_SECONDS: 600,
      DRIVE_PROCESS: false,
      LOCAL_DRIVE_FOLDER: "",
      OWNER_EMAIL: "invalido",
      TRANSCRIPTS_FILE: "transcripts.txt",
      FEED_CACHE_DIR: "data/cache",
    },
    publication: { website: "travelrpg.com", language: "pt_BR" },
    audio: {
      fade_seconds: 0.005,
      compressor_ratio: 0.5,
      compressor_attack_ms: 0,
    },
  });
  const res = validateSettingsDraft(draft);
  assert.equal(res.ok, false);
  assert.equal(
    res.fieldErrors["setting-LOCAL_DRIVE_FOLDER"],
    "Informe uma pasta.",
  );
  assert.equal(
    res.fieldErrors["setting-OWNER_EMAIL"],
    "Informe um e-mail válido, como nome@dominio.com, ou deixe em branco.",
  );
  assert.equal(
    res.fieldErrors["setting-TRANSCRIPTS_FILE"],
    "Informe o nome de um arquivo .html, como transcripts.html.",
  );
  assert.equal(
    res.fieldErrors["setting-publication-website"],
    "Informe um endereço que comece com https:// ou http://.",
  );
  assert.equal(
    res.fieldErrors["setting-publication-language"],
    "Use um código de idioma, como pt-BR.",
  );
  assert.equal(
    res.fieldErrors["setting-audio-compressor_ratio"],
    "A razão do compressor deve ser 1 ou maior.",
  );
  assert.equal(
    res.fieldErrors["setting-audio-compressor_attack_ms"],
    "Informe um tempo maior que zero.",
  );
});

test("format helpers render minutes and megabytes cleanly", () => {
  assert.equal(formatMinutesHelp(600), "= 10 min");
  assert.equal(formatMegabytesHelp(10485760), "≈ 10 MB");
});
