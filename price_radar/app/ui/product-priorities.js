const productPriorities = (() => {
  const criteria = ["price", "composition", "public", "experience"];

  function storage(getStorage, scope) {
    const prefix = `price-radar:priorities:v1:${scope}:`;

    function read(key) {
      try {
        return JSON.parse(getStorage().getItem(prefix + key));
      } catch {
        return null;
      }
    }

    function write(key, value) {
      try {
        const backend = getStorage();
        if (value == null) backend.removeItem(prefix + key);
        else backend.setItem(prefix + key, JSON.stringify(value));
        return true;
      } catch {
        return false;
      }
    }

    return {
      profile() {
        const saved = read("profile");
        const weights = Object.fromEntries(criteria.map(id => {
          const value = saved?.weights?.[id];
          return [id, Number.isInteger(value) && value >= 0 && value <= 100 ? value : 25];
        }));
        return { order: saved?.order === "priorities" ? "priorities" : "default", weights };
      },
      saveProfile: profile => write("profile", profile),
      entry: key => read(`variant:${key}`),
      saveEntry: (key, entry) => write(`variant:${key}`, entry),
    };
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

  return { criteria, storage, rank };
})();
