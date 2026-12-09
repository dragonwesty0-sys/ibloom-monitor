const encoder = new TextEncoder();
const EPHEMERAL = 64;
const UPDATE = '更新';
const SEARCH = '商品';

function reply(content, type = 4) {
  return Response.json({ type, data: { content, flags: EPHEMERAL } });
}

function hexBytes(hex, length) {
  if (!hex || hex.length !== length * 2 || !/^[0-9a-f]+$/i.test(hex)) {
    throw new Error('Invalid signature encoding');
  }
  return Uint8Array.from(hex.match(/../g), (byte) => Number.parseInt(byte, 16));
}

async function isAuthentic(request, body, env) {
  const timestamp = request.headers.get('X-Signature-Timestamp');
  if (!timestamp || !/^\d{10}$/.test(timestamp)) return false;
  if (Math.abs(Date.now() / 1000 - Number(timestamp)) > 300) return false;
  try {
    const publicKey = await crypto.subtle.importKey(
      'raw', hexBytes(env.DISCORD_PUBLIC_KEY, 32), 'Ed25519', false, ['verify'],
    );
    return await crypto.subtle.verify(
      'Ed25519', publicKey, hexBytes(request.headers.get('X-Signature-Ed25519'), 64),
      encoder.encode(timestamp + body),
    );
  } catch {
    return false;
  }
}

async function triggerMonitor(interaction, env) {
  let accepted = false;
  try {
    const response = await fetch(
      'https://api.github.com/repos/dragonwesty0-sys/ibloom-monitor/actions/workflows/monitor.yml/dispatches',
      {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
          Accept: 'application/vnd.github+json',
          'User-Agent': 'ibloom-discord-command',
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({ ref: 'main', inputs: { report_result: true } }),
        signal: AbortSignal.timeout(10000),
      },
    );
    accepted = response.ok;
    if (!accepted) console.error('GitHub dispatch HTTP', response.status);
  } catch {
    console.error('GitHub dispatch request failed');
  }

  await finish(interaction, accepted
    ? 'iBLOOMの確認を開始しました。結果は監視通知チャンネルに届きます。'
    : '監視の起動を確認できませんでした。GitHub Actionsの実行履歴を確認してください。');
}

async function finish(interaction, content) {
  try {
    const response = await fetch(
      `https://discord.com/api/v10/webhooks/${interaction.application_id}/${interaction.token}/messages/@original`,
      {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ content, allowed_mentions: { parse: [] } }),
        signal: AbortSignal.timeout(10000),
      },
    );
    if (!response.ok) console.error('Discord response HTTP', response.status);
  } catch {
    console.error('Discord response request failed');
  }
}

function normalize(text) {
  return text.normalize('NFKC').toLowerCase()
    .replace(/[ァ-ヶ]/g, (letter) => String.fromCharCode(letter.charCodeAt(0) - 0x60));
}

function yen(value) {
  return `¥${value.toLocaleString('ja-JP')}`;
}

export function formatSearch(state, query) {
  if (!state.products || !Object.keys(state.products).length) {
    return '商品データがまだありません。';
  }
  const terms = normalize(query).trim().split(/\s+/);
  const matches = Object.values(state.products).filter((product) => {
    const title = normalize(product.title);
    const variants = Object.values(product.variants);
    return terms.every((term) => title.includes(term)
      || variants.some((variant) => normalize(variant.title).includes(term)));
  });
  const checked = state.catalog_checked_at
    ? new Intl.DateTimeFormat('ja-JP', {
      dateStyle: 'short', timeStyle: 'short', timeZone: 'Asia/Tokyo',
    }).format(new Date(state.catalog_checked_at))
    : '記録なし';
  const lines = matches.slice(0, 5).map((product) => {
    const variants = Object.values(product.variants);
    const available = variants.filter((variant) => variant.available).length;
    const prices = variants.map((variant) => Number(variant.price)).filter(Number.isFinite);
    const min = Math.min(...prices);
    const max = Math.max(...prices);
    const price = !prices.length ? '価格不明' : min === max ? yen(min) : `${yen(min)}〜${yen(max)}`;
    const stock = !available ? '売り切れ' : available === variants.length
      ? '在庫あり' : `一部在庫あり（${available}/${variants.length}種類）`;
    return `**${product.title.slice(0, 100)}**｜${price}｜${stock}\n<${product.url}>`;
  });
  const heading = matches.length
    ? `商品検索 ${matches.length}件（うち${lines.length}件を表示）`
    : '該当する商品がありませんでした。';
  return [heading, ...lines, `商品データ確認時刻（日本時間） ${checked}`].join('\n\n').slice(0, 1950);
}

async function searchProducts(interaction, query) {
  let content;
  try {
    const response = await fetch(
      'https://raw.githubusercontent.com/dragonwesty0-sys/ibloom-monitor/main/state.json',
      { cache: 'no-store', signal: AbortSignal.timeout(10000) },
    );
    if (!response.ok) throw new Error('Catalog download failed');
    content = formatSearch(await response.json(), query);
  } catch {
    content = '商品データを取得できませんでした。';
  }
  await finish(interaction, content);
}

export default {
  async fetch(request, env, ctx) {
    if (request.method !== 'POST') return new Response(null, { status: 405 });
    const body = await request.text();
    if (!(await isAuthentic(request, body, env))) return new Response(null, { status: 401 });
    let interaction;
    try {
      interaction = JSON.parse(body);
    } catch {
      return new Response(null, { status: 400 });
    }
    if (interaction.type === 1) return Response.json({ type: 1 });
    if (interaction.type !== 2 || ![UPDATE, SEARCH].includes(interaction.data?.name)) {
      return reply('このコマンドは利用できません。');
    }
    if (!env.ALLOWED_GUILD_ID || !env.ALLOWED_USER_ID
        || interaction.guild_id !== env.ALLOWED_GUILD_ID
        || interaction.member?.user?.id !== env.ALLOWED_USER_ID) {
      return reply('このサーバーまたはアカウントでは実行できません。');
    }
    if (interaction.data.name === SEARCH) {
      const query = interaction.data.options?.find((option) => option.name === '商品名')?.value;
      if (typeof query !== 'string' || !query.trim() || query.length > 60) {
        return reply('60文字以内で商品名を入力してください。');
      }
      ctx.waitUntil(searchProducts(interaction, query.trim()));
    } else {
      if (!env.GITHUB_DISPATCH_TOKEN) return reply('GitHubとの接続設定が必要です。');
      ctx.waitUntil(triggerMonitor(interaction, env));
    }
    return Response.json({ type: 5, data: { flags: EPHEMERAL } });
  },
};
