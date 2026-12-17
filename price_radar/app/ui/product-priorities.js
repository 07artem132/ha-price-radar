const productPriorities = (() => {
  const criteria = ["price", "composition", "public", "experience"];

  const endpoint = new URL("products/priorities", document.baseURI);

  async function load() {
    const response = await fetch(endpoint, { cache: "no-store" });
    if (!response.ok) throw new Error(response.status);
    return response.json();
  }

  async function save(scope, change) {
    const response = await fetch(endpoint, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope, ...change }),
    });
    if (!response.ok) throw new Error(response.status);
  }

  function legacyKeys() {
    const prefix = `price-radar:priorities:v1:${new URL(document.baseURI).pathname}:`;
    try {
      return Object.keys(localStorage).filter(key => key === prefix + "profile" || key.startsWith(prefix + "variant:"));
    } catch {
      return [];
    }
  }

  async function importLegacy(scope) {
    const originals = new Map(legacyKeys().map(key => [key, localStorage.getItem(key)]));
    const data = { profile: null, entries: {} };
    for (const [key, raw] of originals) {
      if (key.endsWith(":profile")) data.profile = JSON.parse(raw);
      else data.entries[key.split(":variant:").pop()] = JSON.parse(raw);
    }
    await save(scope, { import: data });
    for (const [key, raw] of originals) {
      if (localStorage.getItem(key) === raw) localStorage.removeItem(key);
    }
  }

  function priceEvidence(offers) {
    let best;
    for (const price of offers) {
      if (!best || price.amount < best.amount) best = price;
    }
    return best;
  }

  function reviewEvidence(reviews) {
    let best;
    for (const review of reviews) {
      if (!best || review.count > best.count || (review.count === best.count &&
          (review.observed_at > best.observed_at || (review.observed_at === best.observed_at &&
            review.source < best.source)))) best = review;
    }
    return best;
  }

  function ratingEvidence(value) {
    if (Number.isInteger(value) && value >= 1 && value <= 5) return { points: (value - 1) * 25, value };
  }

  // All ranked variants use the same denominator; absence is never a zero score.
  function rank(variants, active) {
    const include = new Set(active.map(({ id }) => id));
    const priceUnits = new Set();
    let minimum = Infinity;
    const candidates = variants.map(({ prices, reviews, personal }, index) => {
      const signals = {};
      if (include.has("price")) {
        for (const { unit } of prices) priceUnits.add(unit);
        const best = priceEvidence(prices);
        if (best) {
          minimum = Math.min(minimum, best.amount);
          signals.price = { value: best };
        }
      }
      if (include.has("public")) {
        const review = reviewEvidence(reviews);
        if (review) {
          const share = review.count / (review.count + 20);
          const raw = (Number(review.mean) - 1) * 25;
          signals.public = { points: 75 + share * (raw - 75), value: review };
        }
      }
      if (include.has("composition") && personal?.ingredients) {
        const evidence = ratingEvidence(personal.composition);
        if (evidence) signals.composition = evidence;
      }
      if (include.has("experience")) {
        const evidence = ratingEvidence(personal?.experience);
        if (evidence) signals.experience = evidence;
      }
      return { index, signals };
    });

    for (const { signals } of candidates) {
      if (priceUnits.size > 1) delete signals.price;
      if (signals.price) signals.price.points = 100 * minimum / signals.price.value.amount;
    }
    const known = candidates.filter(({ signals }) => Object.keys(signals).length);
    const shared = known.length < 2 ? [] : active.filter(({ id }) => known.every(candidate => candidate.signals[id]));
    const total = shared.reduce((sum, { weight }) => sum + weight, 0);
    if (total) {
      for (const candidate of known) {
        candidate.score = shared.reduce((sum, { id, weight }) => sum + candidate.signals[id].points * weight / total, 0);
      }
      known.sort((a, b) => b.score - a.score);
    }
    let position = 0;
    return {
      ordered: total ? candidates.map(candidate => candidate.score == null ? candidate : known[position++]) : candidates,
      shared,
      total,
      known: known.length,
    };
  }

  return { criteria, load, save, legacyKeys, importLegacy, rank };
})();
