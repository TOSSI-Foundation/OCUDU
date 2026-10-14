#pragma once

#include <cstddef>
#include <deque>
#include <vector>

namespace ocudu {
namespace csi_ml {

/// \brief Fixed-size sliding window of the most recent effective_cqi samples for one UE.
///
/// This is the paper's input window x_k (Eq. 4): the P most recent report-spaced effective_cqi
/// samples. Direct adaptation of bsr_periodicity_predictor.h's interarrival_window. Values are
/// stored oldest-first (index 0 = oldest, back() = newest), the convention the Python training
/// scripts also use when building windows.
class csi_history_window
{
public:
  explicit csi_history_window(std::size_t window_size = 4) : window_size_(window_size) {}

  /// Push the newest effective_cqi sample, evicting the oldest when over capacity.
  void push(float effective_cqi)
  {
    values_.push_back(effective_cqi);
    while (values_.size() > window_size_) {
      values_.pop_front();
    }
  }

  bool full() const { return values_.size() == window_size_; }

  std::size_t size() const { return values_.size(); }

  /// Materialize the window oldest-first for the predictor.
  std::vector<float> to_vector() const { return std::vector<float>(values_.begin(), values_.end()); }

  void clear() { values_.clear(); }

private:
  std::size_t       window_size_;
  std::deque<float> values_;
};

} // namespace csi_ml
} // namespace ocudu
