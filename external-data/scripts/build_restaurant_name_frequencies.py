"""Rebuild the discovery matcher's bundled counts from local Parquet exports."""
import argparse
from collections import Counter
from hashlib import file_digest
import json
from pathlib import Path

import pyarrow.parquet as pq

from restaurant_name_matching import FREQUENCIES, name_words


def listing_counts(path, *, us_foursquare=False):
    words, joined, either = Counter(), Counter(), Counter()
    count = 0
    columns = ["name", "country"] if us_foursquare else ["name"]
    for batch in pq.ParquetFile(path).iter_batches(columns=columns):
        for row in batch.to_pylist():
            if us_foursquare and row["country"] != "US":
                continue
            tokens = name_words(row["name"])
            if not tokens:
                continue
            count += 1
            single = set(tokens)
            pairs = {x + y for x, y in zip(tokens, tokens[1:])}
            words.update(single)
            joined.update(pairs)
            either.update(single | pairs)
    return count, words, joined, either


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("foursquare", type=Path, help="Downriver Foursquare food places")
    parser.add_argument("overture", type=Path, help="National Overture food venue categories")
    args = parser.parse_args()
    local, words, pairs, local_union = listing_counts(args.foursquare, us_foursquare=True)
    national, us_words, us_pairs, us_union = listing_counts(args.overture)
    # Only store overrides where a compound exists in both forms somewhere.
    # A chain's nationally common compound should not become a rare anchor
    # just because its local sample happens to use the other spelling.
    compounds = {}
    for key in pairs.keys() | us_pairs.keys():
        if key in words or key in us_words:
            df = max(local_union[key], round(us_union[key] * local / national))
            if df > words[key]:
                compounds[key] = df
    def source(path):
        with path.open("rb") as stream:
            return {"file": path.name, "sha256": file_digest(stream, "sha256").hexdigest()}

    data = dict(foursquare_source=source(args.foursquare), overture_source=source(args.overture),
                local_listings=local, national_listings=national,
                word_counts=words, compound_counts=compounds)
    FREQUENCIES.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=1) + "\n")


if __name__ == "__main__":
    main()
