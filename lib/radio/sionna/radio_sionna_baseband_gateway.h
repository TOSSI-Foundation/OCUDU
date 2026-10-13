#pragma once

#include "ocudu/channel/sionna/cir_source.h"
#include "ocudu/channel/sionna/sionna_channel_engine.h"
#include "ocudu/gateways/baseband/baseband_gateway.h"
#include "ocudu/gateways/baseband/baseband_gateway_receiver.h"
#include "ocudu/gateways/baseband/baseband_gateway_transmitter.h"
#include "ocudu/gateways/baseband/buffer/baseband_gateway_buffer_reader.h"
#include "ocudu/gateways/baseband/buffer/baseband_gateway_buffer_writer.h"
#include "ocudu/ocudulog/ocudulog.h"
#include <atomic>
#include <memory>
#include <string>
#include <vector>

namespace ocudu {

class radio_sionna_baseband_gateway : public baseband_gateway
{
public:
  radio_sionna_baseband_gateway(baseband_gateway&           gateway_,
                                std::shared_ptr<cir_source> source,
                                unsigned                    nof_tx_channels,
                                unsigned                    nof_rx_channels,
                                unsigned                    max_block_size,
                                unsigned                    max_taps,
                                ocudulog::basic_logger&     logger_);

  baseband_gateway_transmitter& get_transmitter() override { return transmitter; }

  baseband_gateway_receiver& get_receiver() override { return receiver; }

  unsigned get_transmitter_optimal_buffer_size() const override
  {
    return gateway.get_transmitter_optimal_buffer_size();
  }

  unsigned get_receiver_optimal_buffer_size() const override { return gateway.get_receiver_optimal_buffer_size(); }

private:
  class transmitter_adaptor : public baseband_gateway_transmitter
  {
  public:
    transmitter_adaptor(radio_sionna_baseband_gateway& parent_) : parent(parent_) {}

    void transmit(const baseband_gateway_buffer_reader&        data,
                  const baseband_gateway_transmitter_metadata& metadata) override;

  private:
    radio_sionna_baseband_gateway& parent;
  };

  class receiver_adaptor : public baseband_gateway_receiver
  {
  public:
    receiver_adaptor(radio_sionna_baseband_gateway& parent_) : parent(parent_) {}

    metadata receive(baseband_gateway_buffer_writer& data) override;

  private:
    radio_sionna_baseband_gateway& parent;
  };

  class filtered_buffer_reader : public baseband_gateway_buffer_reader
  {
  public:
    filtered_buffer_reader(const std::vector<std::vector<ci16_t>>& data_, unsigned nof_samples_) :
      data(data_), nof_samples(nof_samples_)
    {
    }

    unsigned get_nof_channels() const override { return data.size(); }

    unsigned get_nof_samples() const override { return nof_samples; }

    span<const ci16_t> get_channel_buffer(unsigned channel_idx) const override
    {
      return span<const ci16_t>(data[channel_idx]).first(nof_samples);
    }

  private:
    const std::vector<std::vector<ci16_t>>& data;
    unsigned                                nof_samples;
  };

  baseband_gateway&                     gateway;
  ocudulog::basic_logger&               logger;
  sionna_channel_engine                 engine_dl;
  sionna_channel_engine                 engine_ul;
  transmitter_adaptor                   transmitter;
  receiver_adaptor                      receiver;
  std::vector<std::vector<ci16_t>>      tx_ci16;
  std::vector<cf_t>                     tx_cf;
  std::vector<cf_t>                     rx_cf;
  unsigned                              max_block;
  unsigned                              nof_rx_channels;
  bool                                  overflow_reported    = false;
  bool                                  rx_overflow_reported = false;
  void add_uplink_noise(span<cf_t> samples);

  double                                ul_noise_sigma       = 0.0;
  double                                ul_noise_target_snr  = 0.0;
  double                                ul_noise_cal_energy  = 0.0;
  uint64_t                              ul_noise_cal_samples = 0;
  bool                                  ul_noise_ready       = false;
  uint64_t                              rx_blocks            = 0;
  double                                rx_energy_in         = 0.0;
  double                                rx_energy_out        = 0.0;
  double                                rx_peak_in           = 0.0;
  uint64_t                              rx_acc_samples       = 0;

  void capture_tx(span<const cf_t> samples, uint64_t ts);
  std::unique_ptr<cf_t[]>               cap_buf;
  std::size_t                           cap_want             = 0;
  std::size_t                           cap_fill             = 0;
  uint64_t                              cap_ts0              = 0;
  uint64_t                              cap_next_ts          = 0;
  uint64_t                              cap_gaps             = 0;
  uint64_t                              cap_poll             = 0;
  std::string                           cap_out;
  std::string                           cap_req;
  std::shared_ptr<std::atomic<bool>>    cap_writing          = std::make_shared<std::atomic<bool>>(false);
};

} // namespace ocudu
