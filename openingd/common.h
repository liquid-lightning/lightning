#ifndef LIGHTNING_OPENINGD_COMMON_H
#define LIGHTNING_OPENINGD_COMMON_H

#include "config.h"
#include <common/utils.h>

struct amount_sat;
struct bitcoin_tx;
struct bitcoin_signature;
struct channel_asset;
struct channel_config;


bool check_config_bounds(const tal_t *ctx,
			 struct amount_sat funding,
			 u32 feerate_per_kw,
			 u32 max_to_self_delay,
			 struct amount_msat min_effective_htlc_capacity,
			 const struct channel_config *remoteconf,
			 const struct channel_config *localconf,
			 bool option_anchors_zero_fee_htlc_tx,
			 const struct channel_asset *asset,
			 char **err_reason);

/* Asset channels: trim no HTLC worth a unit (ASSET_DUST_LIMIT), and accept
 * only as many HTLCs as half of what the fee reserve pays for (the peer
 * does the same), so the commitment always pays the relay floor (see
 * check_config_bounds). */
void asset_channel_config(struct channel_config *localconf,
			  const struct channel_asset *asset);

bool anchors_negotiated(struct feature_set *our_features,
			const u8 *their_features);

struct amount_sat max_channel_funding(const struct feature_set *our_features,
				      const u8 *their_features);

u8 *no_upfront_shutdown_script(const tal_t *ctx,
			       bool developer,
			       struct feature_set *our_features,
			       const u8 *their_features);

void validate_initial_commitment_signature(int hsm_fd,
					   struct bitcoin_tx *tx,
					   struct bitcoin_signature *sig);

char *validate_remote_upfront_shutdown(const tal_t *ctx,
				       struct feature_set *our_features,
				       const u8 *their_features,
				       u8 *shutdown_scriptpubkey STEALS,
				       u8 **state_script);
#endif /* LIGHTNING_OPENINGD_COMMON_H */
