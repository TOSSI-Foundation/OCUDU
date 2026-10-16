#include "radio_sionna_baseband_gateway.h"
#include "ocudu/ocuduvec/conversion.h"
#include "ocudu/support/error_handling.h"
#include <algorithm>
#include <cmath>
#include <cstdlib>
#include <random>
#include <limits>
#include <cstdio>
#include <fstream>
#include <sstream>
#include <thread>
#include <unistd.h>

using namespace ocudu;

static constexpr float ci16_cf_scaling = std::numeric_limits<int16_t>::max();

radio_sionna_baseband_gateway::radio_sionna_baseband_gateway(baseband_gateway&           gateway_,
                                                             std::shared_ptr<cir_source> source,
                                                             unsigned                    nof_tx_channels,
                                                             unsigned                    nof_rx_channels_,
                                                             unsigned                    max_block_size,
                                                             unsigned                    max_taps,
                                                             ocudulog::basic_logger&     logger_) :
  gateway(gateway_),
  logger(logger_),
  engine_dl(source, nof_tx_channels, max_block_size, max_taps),
  engine_ul(source, std::max(1U, nof_rx_channels_), max_block_size, max_taps),
  transmitter(*this),
  receiver(*this),
  tx_cf(max_block_size),
  rx_cf(max_block_size),
  max_block(max_block_size),
  nof_rx_channels(std::max(1U, nof_rx_channels_))
{
  if (const char* env = std::getenv("OCUDU_SIONNA_UL_SNR_DB")) {
    ul_noise_target_snr = std::atof(env);
    if (ul_noise_target_snr > 0.0) {
      logger.info("Sionna uplink noise: targeting {:.1f} dB SNR at the calibrated signal level.",
                  ul_noise_target_snr);
    }
  }

  tx_ci16.resize(nof_tx_channels);
  for (std::vector<ci16_t>& buffer : tx_ci16) {
    buffer.resize(max_block_size);
  }
}

void radio_sionna_baseband_gateway::add_uplink_noise(span<cf_t> samples)
{
  static std::mt19937                    rng(0x5104ba5e);
  static std::normal_distribution<float> gauss(0.0F, 1.0F);

  if (samples.empty()) {
    return;
  }

  double block_energy = 0.0;
  for (const cf_t& sample : samples) {
    block_energy += std::norm(sample);
  }
  const double mean_energy = block_energy / samples.size();

  if (!ul_noise_ready) {
    constexpr double calibration_floor = 1e-12;
    if (mean_energy > calibration_floor) {
      ul_noise_cal_energy += block_energy;
      ul_noise_cal_samples += samples.size();
    }
    constexpr uint64_t calibration_samples = 200000;
    if (ul_noise_cal_samples >= calibration_samples) {
      const double signal_rms = std::sqrt(ul_noise_cal_energy / ul_noise_cal_samples);
      const double snr_linear = std::pow(10.0, ul_noise_target_snr / 10.0);
      ul_noise_sigma          = signal_rms / std::sqrt(snr_linear);
      ul_noise_ready          = true;
      logger.info("Sionna uplink noise: calibrated on rms {:.3e}, floor sigma {:.3e} "
                  "({:.1f} dB SNR at that level).",
                  signal_rms, ul_noise_sigma, ul_noise_target_snr);
    }
    return;
  }

  const float component = static_cast<float>(ul_noise_sigma / std::sqrt(2.0));
  for (cf_t& sample : samples) {
    sample += cf_t(component * gauss(rng), component * gauss(rng));
  }
}

void radio_sionna_baseband_gateway::capture_tx(span<const cf_t> samples, uint64_t ts)
{
  if (!cap_buf) {
    if ((cap_poll++ % 2000) != 0 || cap_writing->load()) {
      return;
    }
    if (cap_req.empty()) {
      cap_req = "/tmp/sionna_iq/capture." + std::to_string(::getpid()) + ".req";
    }
    std::ifstream req(cap_req);
    if (!req) {
      return;
    }
    std::size_t want = 0;
    std::string out;
    req >> want >> out;
    auto name_ok = [](const std::string& n) {
      const std::string pre = "cap_", ext = ".cf32";
      if (n.size() <= pre.size() + ext.size() || n.size() > 128 || n.compare(0, pre.size(), pre) != 0 ||
          n.compare(n.size() - ext.size(), ext.size(), ext) != 0) {
        return false;
      }
      for (std::size_t i = pre.size(); i < n.size() - ext.size(); ++i) {
        char c = n[i];
        if (!((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-')) {
          return false;
        }
      }
      return true;
    };
    if (want == 0 || want > (std::size_t(1) << 24) || !name_ok(out)) {
      logger.warning("Sionna capture: ignoring malformed request {}", cap_req);
      std::remove(cap_req.c_str());
      return;
    }
    cap_buf.reset(new cf_t[want]);
    cap_want    = want;
    cap_fill    = 0;
    cap_out     = "/tmp/sionna_iq/" + out;
    cap_gaps    = 0;
    cap_ts0     = ts;
    cap_next_ts = ts;
    logger.info("Sionna capture: recording {} downlink samples to {}", want, out);
  }

  if (ts != cap_next_ts) {
    ++cap_gaps;
  }
  std::size_t n = std::min<std::size_t>(samples.size(), cap_want - cap_fill);
  std::copy(samples.begin(), samples.begin() + n, cap_buf.get() + cap_fill);
  cap_fill += n;
  cap_next_ts = ts + samples.size();
  if (cap_fill < cap_want) {
    return;
  }

  cap_writing->store(true);
  uint64_t gaps = cap_gaps;
  std::thread([buf = std::move(cap_buf), want = cap_want, out = cap_out, req = cap_req, ts0 = cap_ts0, gaps,
               writing = cap_writing]() {
    if (std::FILE* f = std::fopen(out.c_str(), "wb")) {
      std::fwrite(buf.get(), sizeof(cf_t), want, f);
      std::fclose(f);
      std::ostringstream js;
      js << "{\"format\": \"cf32\", \"nof_samples\": " << want << ", \"first_ts\": " << ts0 << ", \"gaps\": " << gaps
         << ", \"channel\": 0, \"pid\": " << ::getpid() << ", \"scaling\": \"int16 full scale = 1.0\"}";
      std::string hdr = out + ".json";
      {
        std::ofstream h(hdr + ".tmp");
        h << js.str();
      }
      std::rename((hdr + ".tmp").c_str(), hdr.c_str());
    }
    std::remove(req.c_str());
    writing->store(false);
  }).detach();
  cap_want = cap_fill = 0;
  logger.info("Sionna capture: buffer full, {} gaps; writing in the background", gaps);
}

void radio_sionna_baseband_gateway::transmitter_adaptor::transmit(
    const baseband_gateway_buffer_reader&        data,
    const baseband_gateway_transmitter_metadata& metadata)
{
  unsigned nof_channels = data.get_nof_channels();
  unsigned nof_samples  = data.get_nof_samples();

  if ((nof_samples > parent.max_block) || (nof_channels > parent.tx_ci16.size())) {
    if (!parent.overflow_reported) {
      parent.logger.warning(
          "Sionna channel bypassed: block of {} samples on {} channels exceeds the configured capacity ({} samples, {} "
          "channels).",
          nof_samples,
          nof_channels,
          parent.max_block,
          parent.tx_ci16.size());
      parent.overflow_reported = true;
    }
    parent.gateway.get_transmitter().transmit(data, metadata);
    return;
  }

  for (unsigned channel_idx = 0; channel_idx != nof_channels; ++channel_idx) {
    span<cf_t> samples = span<cf_t>(parent.tx_cf).first(nof_samples);
    ocuduvec::convert(samples, data.get_channel_buffer(channel_idx), ci16_cf_scaling);

    if (channel_idx == 0) {
      parent.capture_tx(samples, metadata.ts);
    }

    parent.engine_dl.process(channel_idx, samples, metadata.ts);

    span<ci16_t> out = span<ci16_t>(parent.tx_ci16[channel_idx]).first(nof_samples);
    ocuduvec::convert(out, samples, ci16_cf_scaling);
  }

  filtered_buffer_reader reader(parent.tx_ci16, nof_samples);
  parent.gateway.get_transmitter().transmit(reader, metadata);
}

baseband_gateway_receiver::metadata
radio_sionna_baseband_gateway::receiver_adaptor::receive(baseband_gateway_buffer_writer& data)
{
  baseband_gateway_receiver::metadata md = parent.gateway.get_receiver().receive(data);

  unsigned nof_channels = data.get_nof_channels();
  unsigned nof_samples  = data.get_nof_samples();

  if ((nof_samples > parent.max_block) || (nof_channels > parent.nof_rx_channels)) {
    if (!parent.rx_overflow_reported) {
      parent.logger.warning("Sionna uplink channel bypassed: block of {} samples on {} channels exceeds the configured "
                            "capacity ({} samples, {} channels).",
                            nof_samples,
                            nof_channels,
                            parent.max_block,
                            parent.nof_rx_channels);
      parent.rx_overflow_reported = true;
    }
    return md;
  }

  for (unsigned channel_idx = 0; channel_idx != nof_channels; ++channel_idx) {
    span<ci16_t> buffer  = data.get_channel_buffer(channel_idx).first(nof_samples);
    span<cf_t>   samples = span<cf_t>(parent.rx_cf).first(nof_samples);
    ocuduvec::convert(samples, buffer, ci16_cf_scaling);

    double energy_in = 0.0;
    double peak_in   = 0.0;
    if (channel_idx == 0) {
      for (const cf_t& sample : samples) {
        double e = std::norm(sample);
        energy_in += e;
        peak_in = std::max(peak_in, e);
      }
    }

    parent.engine_ul.process(channel_idx, samples, md.ts);

    if (parent.ul_noise_target_snr > 0.0) {
      parent.add_uplink_noise(samples);
    }

    if (channel_idx == 0) {
      double energy_out = 0.0;
      for (const cf_t& sample : samples) {
        energy_out += std::norm(sample);
      }
      parent.rx_energy_in += energy_in;
      parent.rx_energy_out += energy_out;
      parent.rx_peak_in = std::max(parent.rx_peak_in, peak_in);
      parent.rx_acc_samples += nof_samples;

      if ((parent.rx_blocks++ % 2000) == 0) {
        double rms_in  = std::sqrt(parent.rx_energy_in / std::max<double>(parent.rx_acc_samples, 1));
        double rms_out = std::sqrt(parent.rx_energy_out / std::max<double>(parent.rx_acc_samples, 1));
        parent.logger.info("Sionna uplink filter: rms in {:.3e} out {:.3e} ({:+.1f} dB), peak in {:.3e}.",
                           rms_in,
                           rms_out,
                           20.0 * std::log10((rms_out + 1e-30) / (rms_in + 1e-30)),
                           std::sqrt(parent.rx_peak_in));
        parent.rx_energy_in = parent.rx_energy_out = parent.rx_peak_in = 0.0;
        parent.rx_acc_samples                                          = 0;
      }
    }

    ocuduvec::convert(buffer, samples, ci16_cf_scaling);
  }

  return md;
}
