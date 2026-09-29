#include "radio_factory_sionna_impl.h"
#include "radio_session_sionna_impl.h"
#include "../zmq/radio_config_zmq_validator.h"
#include "../zmq/radio_factory_zmq_impl.h"
#include "../rfsimulator/radio_config_rfsimulator_validator.h"
#include "../rfsimulator/radio_factory_rfsimulator_impl.h"
#include "ocudu/channel/sionna/cir_artifact.h"
#include "ocudu/channel/sionna/cir_source.h"
#include "ocudu/channel/sionna/cir_zmq_receiver.h"
#include "ocudu/ocudulog/ocudulog.h"
#include <algorithm>
#include <cmath>
#include <memory>
#include <string>
#include <vector>

using namespace ocudu;

static bool sionna_transport_is_zmq(const std::string& device_args)
{
  const std::string key = "transport=";
  size_t            pos = device_args.find(key);
  if (pos == std::string::npos) {
    return false;
  }
  size_t      start = pos + key.size();
  size_t      end   = device_args.find_first_of(",; ", start);
  std::string value = device_args.substr(start, (end == std::string::npos) ? end : end - start);
  return value == "zmq";
}

class sionna_config_validator : public ocudu::radio_configuration::validator
{
public:
  bool is_configuration_valid(const ocudu::radio_configuration::radio& /* config */) const override
  {
    return true;
  }
};

static constexpr unsigned default_max_block_size = 61440;
static constexpr double srate_relative_tolerance = 1e-6;
static constexpr unsigned max_supported_taps = 64;
static constexpr unsigned max_supported_antennas = 4;

namespace {

std::vector<std::string> split_args(const std::string& args)
{
  std::vector<std::string> entries;
  size_t                   start = 0;
  while (start <= args.size()) {
    size_t end = args.find(',', start);
    if (end == std::string::npos) {
      end = args.size();
    }
    std::string entry = args.substr(start, end - start);
    if (!entry.empty()) {
      entries.push_back(entry);
    }
    start = end + 1;
  }
  return entries;
}

std::vector<std::string> get_arg_values(const std::string& args, const std::string& key)
{
  std::vector<std::string> values;
  for (const std::string& entry : split_args(args)) {
    size_t sep = entry.find('=');
    if (sep == std::string::npos) {
      continue;
    }
    if (entry.substr(0, sep) == key) {
      values.push_back(entry.substr(sep + 1));
    }
  }
  return values;
}

std::string get_arg_value(const std::string& args, const std::string& key)
{
  std::vector<std::string> values = get_arg_values(args, key);
  return values.empty() ? std::string{} : values.front();
}

} // namespace

std::unique_ptr<radio_session> radio_factory_sionna_impl::create(const radio_configuration::radio& config,
                                                                 task_executor&                    async_task_executor,
                                                                 radio_event_notifier&             notifier)
{
  ocudulog::basic_logger& logger = ocudulog::fetch_basic_logger("RF", false);

  std::string              manifest_path  = get_arg_value(config.args, "cir");
  std::vector<std::string> live_addresses = get_arg_values(config.args, "live");
  if (manifest_path.empty() && live_addresses.empty()) {
    logger.error("Sionna radio requires a channel source in the device arguments: 'cir=/path/manifest.json' for an "
                 "artifact, 'live=tcp://host:port' for live updates. Repeat 'live=' once per cell for a "
                 "multi-cell radio, in cell order.");
    return nullptr;
  }

  unsigned nof_tx_channels = 0;
  for (const radio_configuration::stream& stream : config.tx_streams) {
    nof_tx_channels = std::max<unsigned>(nof_tx_channels, stream.channels.size());
  }

  unsigned nof_streams = std::max<unsigned>(config.tx_streams.size(), 1);
  std::vector<std::shared_ptr<swappable_cir_source>> sources;
  sources.reserve(nof_streams);
  for (unsigned i = 0; i != nof_streams; ++i) {
    sources.push_back(std::make_shared<swappable_cir_source>());
  }

  if (!live_addresses.empty() && live_addresses.size() != nof_streams) {
    logger.error("Sionna radio was given {} 'live=' address(es) for {} cell(s). Provide one per cell, in cell "
                 "order.",
                 live_addresses.size(),
                 nof_streams);
    return nullptr;
  }

  if (!manifest_path.empty()) {
    expected<cir_artifact, std::string> artifact = load_cir_artifact(manifest_path);
    if (!artifact.has_value()) {
      logger.error("Failed to load the Sionna CIR artifact: {}", artifact.error());
      return nullptr;
    }

    double srate_error = std::abs(artifact->fs_hz - config.sampling_rate_Hz);
    if (srate_error > (srate_relative_tolerance * config.sampling_rate_Hz)) {
      logger.error(
          "Sionna CIR artifact sampling rate (i.e., {} Hz) does not match the radio sampling rate (i.e., {} Hz).",
          artifact->fs_hz,
          config.sampling_rate_Hz);
      return nullptr;
    }

    if (nof_tx_channels > artifact->nof_tx_ant) {
      logger.error("Sionna CIR artifact provides {} transmit antennas but the radio configures {} channels.",
                   artifact->nof_tx_ant,
                   nof_tx_channels);
      return nullptr;
    }

    logger.info("Sionna channel enabled: scene='{}', {} snapshot(s), {} tap(s), {}x{} antennas, normalization '{}'.",
                artifact->scene,
                artifact->nof_snapshots,
                artifact->nof_taps,
                artifact->nof_rx_ant,
                artifact->nof_tx_ant,
                artifact->normalization);

    auto shared_artifact = std::make_shared<const cir_artifact>(std::move(*artifact));
    for (auto& cell_source : sources) {
      cell_source->publish(shared_artifact);
    }
    if (sources.size() > 1) {
      logger.warning("Sionna CIR artifact applied to all {} cells: they will radiate identical propagation. Use "
                     "one 'live=' address per cell for cells that differ.",
                     sources.size());
    }
  }

  std::vector<std::unique_ptr<cir_zmq_receiver>> receivers;
  receivers.reserve(live_addresses.size());
  for (unsigned cell_id = 0; cell_id != live_addresses.size(); ++cell_id) {
    auto receiver = std::make_unique<cir_zmq_receiver>(live_addresses[cell_id],
                                                        sources[cell_id],
                                                        config.sampling_rate_Hz,
                                                        max_supported_antennas,
                                                        max_supported_antennas);
    if (!receiver->is_successful()) {
      logger.error("Failed to start the Sionna live channel receiver for cell {} on '{}'.",
                   cell_id,
                   live_addresses[cell_id]);
      return nullptr;
    }
    receivers.push_back(std::move(receiver));
  }
  if (!live_addresses.empty() && manifest_path.empty()) {
    logger.info("Sionna live channel: {} cell(s) subscribed, waiting for the first update on each; samples pass "
                "through until then.",
                live_addresses.size());
  }

  std::unique_ptr<radio_session> transport;
  if (sionna_transport_is_zmq(config.args)) {
    logger.info("Sionna channel over the zmq transport.");
    radio_factory_zmq_impl transport_factory;
    transport = transport_factory.create(config, async_task_executor, notifier);
  } else {
    logger.info("Sionna channel over the rfsimulator transport.");
    radio_factory_rfsimulator_impl transport_factory;
    transport = transport_factory.create(config, async_task_executor, notifier);
  }
  if (!transport) {
    logger.error("Failed to create the transport radio session for the Sionna radio.");
    return nullptr;
  }

  std::vector<std::shared_ptr<cir_source>> channel_sources(sources.begin(), sources.end());

  return std::make_unique<radio_session_sionna_impl>(std::move(transport),
                                                     std::move(channel_sources),
                                                     std::move(receivers),
                                                     config,
                                                     default_max_block_size,
                                                     max_supported_taps);
}

const radio_configuration::validator& radio_factory_sionna_impl::get_configuration_validator() const
{
  static sionna_config_validator config_validator;
  return config_validator;
}
