// © 2020 Erik Rigtorp <erik@rigtorp.se>
// SPDX-License-Identifier: MIT

#include <array>
#include <atomic>
#include <charconv>
#include <cinttypes>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <map>
#include <string>
#include <string_view>
#include <thread>
#include <unordered_map>
#include <utility>
#include <vector>

#include <cpuid.h>
#include <immintrin.h>
#include <sched.h>
#include <unistd.h>

namespace {

enum class Mode {
  RW,
  RMW,
};

enum class Isa {
  AVX,
  AVX2,
  AVX512BW,
};

const char *isa_name(Isa isa) {
  switch (isa) {
  case Isa::AVX:
    return "AVX";
  case Isa::AVX2:
    return "AVX2";
  case Isa::AVX512BW:
    return "AVX-512F + AVX-512BW";
  }
  return "unknown";
}

bool cpu_supports(Isa isa) {
  __builtin_cpu_init();
  switch (isa) {
  case Isa::AVX:
    return __builtin_cpu_supports("avx") != 0;
  case Isa::AVX2:
    return __builtin_cpu_supports("avx2") != 0;
  case Isa::AVX512BW:
    return __builtin_cpu_supports("avx512f") != 0 &&
           __builtin_cpu_supports("avx512bw") != 0;
  }
  return false;
}

struct CpuInfo {
  std::string vendor;
  std::string brand;
  unsigned family = 0;
  unsigned model = 0;
  unsigned stepping = 0;
};

CpuInfo get_cpu_info() {
  CpuInfo info;
  unsigned eax = 0, ebx = 0, ecx = 0, edx = 0;
  if (__get_cpuid(0, &eax, &ebx, &ecx, &edx)) {
    char vendor[13] = {};
    std::memcpy(vendor + 0, &ebx, 4);
    std::memcpy(vendor + 4, &edx, 4);
    std::memcpy(vendor + 8, &ecx, 4);
    info.vendor = vendor;
  }
  if (__get_cpuid(1, &eax, &ebx, &ecx, &edx)) {
    unsigned base_family = (eax >> 8) & 0xfu;
    unsigned ext_family = (eax >> 20) & 0xffu;
    unsigned base_model = (eax >> 4) & 0xfu;
    unsigned ext_model = (eax >> 16) & 0xfu;
    info.family =
        (base_family == 0xfu) ? (base_family + ext_family) : base_family;
    info.model = (base_family == 0x6u || base_family == 0xfu)
                     ? ((ext_model << 4) | base_model)
                     : base_model;
    info.stepping = eax & 0xfu;
  }
  unsigned max_ext = __get_cpuid_max(0x80000000u, nullptr);
  if (max_ext >= 0x80000004u) {
    char brand[49] = {};
    for (unsigned i = 0; i < 3; ++i) {
      __get_cpuid(0x80000002u + i, &eax, &ebx, &ecx, &edx);
      std::memcpy(brand + i * 16 + 0, &eax, 4);
      std::memcpy(brand + i * 16 + 4, &ebx, 4);
      std::memcpy(brand + i * 16 + 8, &ecx, 4);
      std::memcpy(brand + i * 16 + 12, &edx, 4);
    }
    std::string_view sv(brand);
    while (!sv.empty() && sv.front() == ' ') {
      sv.remove_prefix(1);
    }
    while (!sv.empty() && sv.back() == ' ') {
      sv.remove_suffix(1);
    }
    info.brand = std::string(sv);
  }
  return info;
}

class Tally {
public:
  explicit Tally(uint64_t full_mask) : full_mask_(full_mask) {}

  inline void record(uint64_t mask) {
    if (mask == 0) {
      ++zeros_;
    } else if (mask == full_mask_) {
      ++ones_;
    } else {
      record_torn(mask);
    }
  }

  void merge_into(std::map<uint64_t, size_t> &out) const {
    if (zeros_ != 0) {
      out[0] += zeros_;
    }
    if (ones_ != 0) {
      out[full_mask_] += ones_;
    }
    for (size_t i = 0; i < cache_used_; ++i) {
      out[cache_[i].first] += cache_[i].second;
    }
    for (const auto &kv : overflow_) {
      out[kv.first] += kv.second;
    }
  }

private:
  __attribute__((noinline)) void record_torn(uint64_t mask) {
    for (size_t i = 0; i < cache_used_; ++i) {
      if (cache_[i].first == mask) {
        ++cache_[i].second;
        return;
      }
    }
    if (cache_used_ < cache_.size()) {
      cache_[cache_used_++] = {mask, 1};
      return;
    }
    ++overflow_[mask];
  }

  uint64_t full_mask_;
  size_t zeros_ = 0;
  size_t ones_ = 0;
  std::array<std::pair<uint64_t, size_t>, 8> cache_{};
  size_t cache_used_ = 0;
  std::unordered_map<uint64_t, size_t> overflow_;
};

// ---------------- 128-bit AVX kernels ----------------

template <bool Aligned>
__attribute__((target("avx"), noinline)) void
reader_128(const char *ptr, size_t iters, Tally &tally) {
  const __m128i ones = _mm_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    uint32_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa (%[ptr]), %%xmm0;"
                   "vpcmpeqb %[ones], %%xmm0, %%xmm0;"
                   "vpmovmskb %%xmm0, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones)
                   : "%xmm0", "memory");
    } else {
      asm volatile("vmovdqu (%[ptr]), %%xmm0;"
                   "vpcmpeqb %[ones], %%xmm0, %%xmm0;"
                   "vpmovmskb %%xmm0, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones)
                   : "%xmm0", "memory");
    }
    tally.record(mask);
  }
}

template <bool Aligned>
__attribute__((target("avx"), noinline)) void
writer_128(char *ptr, const std::atomic<bool> &stop) {
  const __m128i zeros = _mm_setzero_si128();
  const __m128i ones = _mm_set1_epi8(-1);
  while (!stop.load(std::memory_order_relaxed)) {
    for (int i = 0; i < 1024; ++i) {
      if constexpr (Aligned) {
        asm volatile("vmovdqa %[zeros], (%[ptr]);"
                     "vmovdqa %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "x"(zeros), [ones] "x"(ones)
                     : "memory");
      } else {
        asm volatile("vmovdqu %[zeros], (%[ptr]);"
                     "vmovdqu %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "x"(zeros), [ones] "x"(ones)
                     : "memory");
      }
    }
  }
}

template <bool Aligned>
__attribute__((target("avx"), noinline)) void rmw_128(char *ptr, size_t iters,
                                                      Tally &tally) {
  const __m128i zeros = _mm_setzero_si128();
  const __m128i ones = _mm_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    const __m128i val = (i & 1) ? zeros : ones;
    uint32_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa (%[ptr]), %%xmm0;"
                   "vpcmpeqb %[ones], %%xmm0, %%xmm0;"
                   "vpmovmskb %%xmm0, %[mask];"
                   "vmovdqa %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones), [val] "x"(val)
                   : "%xmm0", "memory");
    } else {
      asm volatile("vmovdqu (%[ptr]), %%xmm0;"
                   "vpcmpeqb %[ones], %%xmm0, %%xmm0;"
                   "vpmovmskb %%xmm0, %[mask];"
                   "vmovdqu %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones), [val] "x"(val)
                   : "%xmm0", "memory");
    }
    tally.record(mask);
  }
}

// ---------------- 256-bit AVX2 kernels ----------------

template <bool Aligned>
__attribute__((target("avx2"), noinline)) void
reader_256(const char *ptr, size_t iters, Tally &tally) {
  const __m256i ones = _mm256_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    uint32_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa (%[ptr]), %%ymm0;"
                   "vpcmpeqb %[ones], %%ymm0, %%ymm0;"
                   "vpmovmskb %%ymm0, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones)
                   : "%ymm0", "memory");
    } else {
      asm volatile("vmovdqu (%[ptr]), %%ymm0;"
                   "vpcmpeqb %[ones], %%ymm0, %%ymm0;"
                   "vpmovmskb %%ymm0, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones)
                   : "%ymm0", "memory");
    }
    tally.record(mask);
  }
}

template <bool Aligned>
__attribute__((target("avx2"), noinline)) void
writer_256(char *ptr, const std::atomic<bool> &stop) {
  const __m256i zeros = _mm256_setzero_si256();
  const __m256i ones = _mm256_set1_epi8(-1);
  while (!stop.load(std::memory_order_relaxed)) {
    for (int i = 0; i < 1024; ++i) {
      if constexpr (Aligned) {
        asm volatile("vmovdqa %[zeros], (%[ptr]);"
                     "vmovdqa %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "x"(zeros), [ones] "x"(ones)
                     : "memory");
      } else {
        asm volatile("vmovdqu %[zeros], (%[ptr]);"
                     "vmovdqu %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "x"(zeros), [ones] "x"(ones)
                     : "memory");
      }
    }
  }
}

template <bool Aligned>
__attribute__((target("avx2"), noinline)) void rmw_256(char *ptr, size_t iters,
                                                       Tally &tally) {
  const __m256i zeros = _mm256_setzero_si256();
  const __m256i ones = _mm256_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    const __m256i val = (i & 1) ? zeros : ones;
    uint32_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa (%[ptr]), %%ymm0;"
                   "vpcmpeqb %[ones], %%ymm0, %%ymm0;"
                   "vpmovmskb %%ymm0, %[mask];"
                   "vmovdqa %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones), [val] "x"(val)
                   : "%ymm0", "memory");
    } else {
      asm volatile("vmovdqu (%[ptr]), %%ymm0;"
                   "vpcmpeqb %[ones], %%ymm0, %%ymm0;"
                   "vpmovmskb %%ymm0, %[mask];"
                   "vmovdqu %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "x"(ones), [val] "x"(val)
                   : "%ymm0", "memory");
    }
    tally.record(mask);
  }
}

// ---------------- 512-bit AVX-512BW kernels ----------------

template <bool Aligned>
__attribute__((target("avx512f,avx512bw"), noinline)) void
reader_512(const char *ptr, size_t iters, Tally &tally) {
  const __m512i ones = _mm512_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    uint64_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa64 (%[ptr]), %%zmm0;"
                   "vpcmpeqb %[ones], %%zmm0, %%k1;"
                   "kmovq %%k1, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "v"(ones)
                   : "%zmm0", "%k1", "memory");
    } else {
      asm volatile("vmovdqu64 (%[ptr]), %%zmm0;"
                   "vpcmpeqb %[ones], %%zmm0, %%k1;"
                   "kmovq %%k1, %[mask];"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "v"(ones)
                   : "%zmm0", "%k1", "memory");
    }
    tally.record(mask);
  }
}

template <bool Aligned>
__attribute__((target("avx512f,avx512bw"), noinline)) void
writer_512(char *ptr, const std::atomic<bool> &stop) {
  const __m512i zeros = _mm512_setzero_si512();
  const __m512i ones = _mm512_set1_epi8(-1);
  while (!stop.load(std::memory_order_relaxed)) {
    for (int i = 0; i < 1024; ++i) {
      if constexpr (Aligned) {
        asm volatile("vmovdqa64 %[zeros], (%[ptr]);"
                     "vmovdqa64 %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "v"(zeros), [ones] "v"(ones)
                     : "memory");
      } else {
        asm volatile("vmovdqu64 %[zeros], (%[ptr]);"
                     "vmovdqu64 %[ones], (%[ptr]);"
                     :
                     : [ptr] "r"(ptr), [zeros] "v"(zeros), [ones] "v"(ones)
                     : "memory");
      }
    }
  }
}

template <bool Aligned>
__attribute__((target("avx512f,avx512bw"), noinline)) void
rmw_512(char *ptr, size_t iters, Tally &tally) {
  const __m512i zeros = _mm512_setzero_si512();
  const __m512i ones = _mm512_set1_epi8(-1);
  for (size_t i = 0; i < iters; ++i) {
    const __m512i val = (i & 1) ? zeros : ones;
    uint64_t mask;
    if constexpr (Aligned) {
      asm volatile("vmovdqa64 (%[ptr]), %%zmm0;"
                   "vpcmpeqb %[ones], %%zmm0, %%k1;"
                   "kmovq %%k1, %[mask];"
                   "vmovdqa64 %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "v"(ones), [val] "v"(val)
                   : "%zmm0", "%k1", "memory");
    } else {
      asm volatile("vmovdqu64 (%[ptr]), %%zmm0;"
                   "vpcmpeqb %[ones], %%zmm0, %%k1;"
                   "kmovq %%k1, %[mask];"
                   "vmovdqu64 %[val], (%[ptr]);"
                   : [mask] "=&r"(mask)
                   : [ptr] "r"(ptr), [ones] "v"(ones), [val] "v"(val)
                   : "%zmm0", "%k1", "memory");
    }
    tally.record(mask);
  }
}

using ReaderFn = void (*)(const char *, size_t, Tally &);
using WriterFn = void (*)(char *, const std::atomic<bool> &);
using RmwFn = void (*)(char *, size_t, Tally &);

struct TestSpec {
  const char *name;
  const char *desc;
  Isa isa;
  size_t width_bytes;
  size_t offset;
  uint64_t full_mask;
  ReaderFn reader;
  WriterFn writer;
  RmwFn rmw;
};

constexpr TestSpec kTests[] = {
    {"128", "16B aligned", Isa::AVX, 16, 0, 0xffffULL, reader_128<true>,
     writer_128<true>, rmw_128<true>},
    {"128u", "16B unaligned (crosses 32B)", Isa::AVX, 16, 20, 0xffffULL,
     reader_128<false>, writer_128<false>, rmw_128<false>},
    {"128s", "16B cacheline split (crosses 64B)", Isa::AVX, 16, 56, 0xffffULL,
     reader_128<false>, writer_128<false>, rmw_128<false>},
    {"128p", "16B page split (crosses 4KiB)", Isa::AVX, 16, 4088, 0xffffULL,
     reader_128<false>, writer_128<false>, rmw_128<false>},
    {"256", "32B aligned", Isa::AVX2, 32, 0, 0xffffffffULL, reader_256<true>,
     writer_256<true>, rmw_256<true>},
    {"256u", "32B unaligned (crosses 32B)", Isa::AVX2, 32, 20, 0xffffffffULL,
     reader_256<false>, writer_256<false>, rmw_256<false>},
    {"256s", "32B cacheline split (crosses 64B)", Isa::AVX2, 32, 48,
     0xffffffffULL, reader_256<false>, writer_256<false>, rmw_256<false>},
    {"256p", "32B page split (crosses 4KiB)", Isa::AVX2, 32, 4080,
     0xffffffffULL, reader_256<false>, writer_256<false>, rmw_256<false>},
    {"512", "64B aligned", Isa::AVX512BW, 64, 0, ~0ULL, reader_512<true>,
     writer_512<true>, rmw_512<true>},
    {"512s", "64B cacheline split (crosses 64B)", Isa::AVX512BW, 64, 32, ~0ULL,
     reader_512<false>, writer_512<false>, rmw_512<false>},
    {"512p", "64B page split (crosses 4KiB)", Isa::AVX512BW, 64, 4064, ~0ULL,
     reader_512<false>, writer_512<false>, rmw_512<false>},
};

const TestSpec *find_test(std::string_view name) {
  for (const auto &spec : kTests) {
    if (name == spec.name) {
      return &spec;
    }
  }
  return nullptr;
}

void pin_thread(int cpu) {
  cpu_set_t set;
  CPU_ZERO(&set);
  CPU_SET(cpu, &set);
  if (sched_setaffinity(0, sizeof(set), &set) == -1) {
    std::perror("sched_setaffinity");
    std::exit(2);
  }
}

struct PairResult {
  std::map<uint64_t, size_t> counts;
  size_t torn_total = 0;
  size_t sample_total = 0;
};

PairResult run_pair(const TestSpec &spec, int cpu0, int cpu1, size_t iters,
                    Mode mode) {
  alignas(4096) char buf[8192] = {};
  char *ptr = buf + spec.offset;

  std::atomic<int> ready{0};
  std::atomic<bool> stop_writer{false};
  Tally tally0(spec.full_mask);
  Tally tally1(spec.full_mask);

  std::thread worker([&] {
    pin_thread(cpu1);
    ready.fetch_add(1, std::memory_order_acq_rel);
    while (ready.load(std::memory_order_acquire) != 2) {
    }
    if (mode == Mode::RW) {
      spec.writer(ptr, stop_writer);
    } else {
      spec.rmw(ptr, iters, tally1);
    }
  });

  pin_thread(cpu0);
  ready.fetch_add(1, std::memory_order_acq_rel);
  while (ready.load(std::memory_order_acquire) != 2) {
  }
  if (mode == Mode::RW) {
    spec.reader(ptr, iters, tally0);
    stop_writer.store(true, std::memory_order_release);
  } else {
    spec.rmw(ptr, iters, tally0);
  }

  worker.join();

  PairResult result;
  tally0.merge_into(result.counts);
  if (mode == Mode::RMW) {
    tally1.merge_into(result.counts);
  }
  for (const auto &[mask, count] : result.counts) {
    result.sample_total += count;
    if (mask != 0 && mask != spec.full_mask) {
      result.torn_total += count;
    }
  }
  return result;
}

struct SweepResult {
  std::map<uint64_t, size_t> counts;
  size_t torn_total = 0;
  size_t sample_total = 0;
  size_t pairs_torn = 0;
  std::pair<int, int> worst_pair = {-1, -1};
  double worst_rate = 0.0;
};

SweepResult run_pairs(const TestSpec &spec,
                      const std::vector<std::pair<int, int>> &pairs,
                      size_t iters, Mode mode) {
  SweepResult sweep;
  for (const auto &[cpu0, cpu1] : pairs) {
    const PairResult pr = run_pair(spec, cpu0, cpu1, iters, mode);
    for (const auto &[mask, count] : pr.counts) {
      sweep.counts[mask] += count;
    }
    sweep.torn_total += pr.torn_total;
    sweep.sample_total += pr.sample_total;
    if (pr.torn_total > 0) {
      ++sweep.pairs_torn;
      const double rate = static_cast<double>(pr.torn_total) /
                          static_cast<double>(pr.sample_total);
      if (rate > sweep.worst_rate) {
        sweep.worst_rate = rate;
        sweep.worst_pair = {cpu0, cpu1};
      }
    }
  }
  return sweep;
}

bool parse_u64(std::string_view sv, uint64_t &out) {
  if (sv.empty()) {
    return false;
  }
  const char *begin = sv.data();
  const char *end = sv.data() + sv.size();
  auto [ptr, ec] = std::from_chars(begin, end, out);
  return ec == std::errc{} && ptr == end;
}

bool parse_cpu_pair(std::string_view sv, std::pair<int, int> &pair) {
  size_t comma = sv.find(',');
  if (comma == std::string_view::npos ||
      sv.find(',', comma + 1) != std::string_view::npos) {
    return false;
  }
  uint64_t a = 0;
  uint64_t b = 0;
  if (!parse_u64(sv.substr(0, comma), a) ||
      !parse_u64(sv.substr(comma + 1), b) || a == b ||
      a >= static_cast<uint64_t>(CPU_SETSIZE) ||
      b >= static_cast<uint64_t>(CPU_SETSIZE)) {
    return false;
  }
  pair = {static_cast<int>(a), static_cast<int>(b)};
  return true;
}

void print_usage(FILE *out) {
  std::fprintf(
      out,
      "isatomic 2.0.0 © 2020 Erik Rigtorp <erik@rigtorp.se>\n"
      "usage: isatomic [-j] [-i iters] [-m rw|rmw] [-c cpu0,cpu1] [-t test]\n"
      "tests if 16B/32B/64B AVX loads/stores are atomic at byte granularity\n"
      "\n"
      "options:\n"
      "  -j              output results as JSON\n"
      "  -i <iters>      iterations per CPU pair (default: 1000000)\n"
      "  -m <mode>       rw (reader+writer, default) or rmw (load+store)\n"
      "  -c <cpu0,cpu1>  pin to a specific CPU pair (default: sweep pairs)\n"
      "  -t <test>       test to run (default: 'all' for all supported "
      "tests):\n");
  for (const auto &spec : kTests) {
    std::fprintf(out, "                    %-7s%s (%s)\n", spec.name, spec.desc,
                 isa_name(spec.isa));
  }
  std::fprintf(out, "\n"
                    "exit codes:\n"
                    "  0: no torn loads/stores detected\n"
                    "  1: torn loads/stores detected\n"
                    "  2: usage error, unsupported ISA, or system error\n");
}

void print_detailed(const TestSpec &spec, const SweepResult &res) {
  const int hex_width = static_cast<int>(spec.width_bytes / 4);
  for (const auto &[mask, count] : res.counts) {
    const bool torn = (mask != 0 && mask != spec.full_mask);
    std::printf("%0*" PRIx64 " %zu%s\n", hex_width, mask, count,
                torn ? " torn load/store!" : "");
  }
}

void print_json_string(std::string_view sv) {
  std::putchar('"');
  for (unsigned char c : sv) {
    switch (c) {
    case '"':
      std::fputs("\\\"", stdout);
      break;
    case '\\':
      std::fputs("\\\\", stdout);
      break;
    case '\b':
      std::fputs("\\b", stdout);
      break;
    case '\f':
      std::fputs("\\f", stdout);
      break;
    case '\n':
      std::fputs("\\n", stdout);
      break;
    case '\r':
      std::fputs("\\r", stdout);
      break;
    case '\t':
      std::fputs("\\t", stdout);
      break;
    default:
      if (c < 0x20) {
        std::printf("\\u%04x", c);
      } else {
        std::putchar(c);
      }
      break;
    }
  }
  std::putchar('"');
}

void print_json_header(const CpuInfo &info, size_t cpu_count, size_t pair_count,
                       Mode mode, uint64_t iters) {
  std::printf("{\n  \"cpu\": {\"brand\": ");
  print_json_string(info.brand.empty() ? info.vendor : info.brand);
  std::printf(", \"vendor\": ");
  print_json_string(info.vendor);
  std::printf(", \"family\": %u, \"model\": %u, \"stepping\": %u},\n",
              info.family, info.model, info.stepping);
  std::printf("  \"cpus\": %zu,\n", cpu_count);
  std::printf("  \"pairs\": %zu,\n", pair_count);
  std::printf("  \"mode\": \"%s\",\n", mode == Mode::RW ? "rw" : "rmw");
  std::printf("  \"iters\": %" PRIu64 ",\n", iters);
  std::printf("  \"tests\": [\n");
}

void print_json_test(const TestSpec &spec, bool supported,
                     const SweepResult &res, size_t pair_count,
                     bool include_counts, bool trailing_comma) {
  std::printf("    {\"name\": ");
  print_json_string(spec.name);
  std::printf(", \"description\": ");
  print_json_string(spec.desc);
  if (!supported) {
    std::printf(", \"result\": \"SKIP\", \"requires\": ");
    print_json_string(isa_name(spec.isa));
    std::printf("}%s\n", trailing_comma ? "," : "");
    return;
  }
  const bool torn = res.torn_total > 0;
  const int hex_width = static_cast<int>(spec.width_bytes / 4);
  std::printf(", \"result\": \"%s\", \"torn\": %zu, \"samples\": %zu, "
              "\"pairs_torn\": %zu, \"pairs_total\": %zu",
              torn ? "TORN" : "ATOMIC", res.torn_total, res.sample_total,
              res.pairs_torn, pair_count);
  if (torn) {
    std::printf(", \"worst_pair\": [%d, %d], \"worst_rate\": %.6f, "
                "\"example_masks\": [",
                res.worst_pair.first, res.worst_pair.second, res.worst_rate);
    int shown = 0;
    for (const auto &[mask, count] : res.counts) {
      if (mask == 0 || mask == spec.full_mask) {
        continue;
      }
      std::printf("%s\"0x%0*" PRIx64 "\"", shown > 0 ? ", " : "", hex_width,
                  mask);
      if (++shown == 4) {
        break;
      }
    }
    std::printf("]");
  }
  if (include_counts) {
    std::printf(", \"counts\": {");
    bool first = true;
    for (const auto &[mask, count] : res.counts) {
      std::printf("%s\"0x%0*" PRIx64 "\": %zu", first ? "" : ", ", hex_width,
                  mask, count);
      first = false;
    }
    std::printf("}");
  }
  std::printf("}%s\n", trailing_comma ? "," : "");
}

} // namespace

int main(int argc, char *argv[]) {
  uint64_t iters = 1000000;
  Mode mode = Mode::RW;
  bool json_output = false;
  const TestSpec *selected_test = nullptr;
  std::string cpu_arg;

  int opt;
  while ((opt = getopt(argc, argv, "hji:m:c:t:")) != -1) {
    switch (opt) {
    case 'h':
      print_usage(stdout);
      return 0;
    case 'j':
      json_output = true;
      break;
    case 'i':
      if (!parse_u64(optarg, iters) || iters == 0) {
        std::fprintf(stderr, "invalid iteration count: %s\n", optarg);
        return 2;
      }
      break;
    case 'm':
      if (std::string_view(optarg) == "rw") {
        mode = Mode::RW;
      } else if (std::string_view(optarg) == "rmw") {
        mode = Mode::RMW;
      } else {
        std::fprintf(stderr, "invalid mode: %s (expected rw or rmw)\n", optarg);
        return 2;
      }
      break;
    case 'c':
      cpu_arg = optarg;
      break;
    case 't':
      if (std::string_view(optarg) == "all") {
        selected_test = nullptr;
      } else if (const TestSpec *spec = find_test(optarg)) {
        selected_test = spec;
      } else {
        std::fprintf(stderr, "unknown test type: %s\n", optarg);
        print_usage(stderr);
        return 2;
      }
      break;
    default:
      print_usage(stderr);
      return 2;
    }
  }

  if (optind != argc) {
    print_usage(stderr);
    return 2;
  }

  size_t cpu_count = 2;
  std::vector<std::pair<int, int>> pairs;
  if (!cpu_arg.empty()) {
    std::pair<int, int> pair;
    if (!parse_cpu_pair(cpu_arg, pair)) {
      std::fprintf(stderr, "invalid CPU pair: %s (expected cpu0,cpu1)\n",
                   cpu_arg.c_str());
      return 2;
    }
    pairs.push_back(pair);
  } else {
    cpu_set_t set;
    CPU_ZERO(&set);
    if (sched_getaffinity(0, sizeof(set), &set) == -1) {
      std::perror("sched_getaffinity");
      return 2;
    }
    std::vector<int> cpus;
    for (int i = 0; i < CPU_SETSIZE; ++i) {
      if (CPU_ISSET(i, &set)) {
        cpus.push_back(i);
      }
    }
    if (cpus.size() < 2) {
      std::fprintf(stderr, "need at least 2 CPUs to run test\n");
      return 2;
    }
    cpu_count = cpus.size();
    for (size_t i = 1; i < cpus.size(); ++i) {
      pairs.emplace_back(cpus[0], cpus[i]);
    }
    if (cpus.size() >= 4) {
      pairs.emplace_back(cpus[cpus.size() - 2], cpus[cpus.size() - 1]);
    }
  }

  const CpuInfo info = get_cpu_info();

  if (selected_test != nullptr) {
    if (!cpu_supports(selected_test->isa)) {
      std::fprintf(stderr, "CPU does not support %s required for test '%s'\n",
                   isa_name(selected_test->isa), selected_test->name);
      return 2;
    }
    const SweepResult res = run_pairs(*selected_test, pairs, iters, mode);
    if (json_output) {
      print_json_header(info, cpu_count, pairs.size(), mode, iters);
      print_json_test(*selected_test, true, res, pairs.size(), true, false);
      std::printf("  ]\n}\n");
    } else {
      print_detailed(*selected_test, res);
    }
    return res.torn_total > 0 ? 1 : 0;
  }

  if (json_output) {
    print_json_header(info, cpu_count, pairs.size(), mode, iters);
    int exit_code = 0;
    const size_t n = std::size(kTests);
    for (size_t i = 0; i < n; ++i) {
      const auto &spec = kTests[i];
      const bool supported = cpu_supports(spec.isa);
      SweepResult res;
      if (supported) {
        res = run_pairs(spec, pairs, iters, mode);
        if (res.torn_total > 0) {
          exit_code = 1;
        }
      }
      print_json_test(spec, supported, res, pairs.size(), false, i + 1 < n);
    }
    std::printf("  ]\n}\n");
    return exit_code;
  }

  const std::string &cpu_label = info.brand.empty() ? info.vendor : info.brand;
  std::printf("CPU: %s (vendor=%s, family=%u, model=%u, stepping=%u)\n",
              cpu_label.c_str(), info.vendor.c_str(), info.family, info.model,
              info.stepping);
  std::printf("CPUs: %zu (%zu %s), mode: %s, iters: %" PRIu64 "\n\n", cpu_count,
              pairs.size(), pairs.size() == 1 ? "pair" : "pairs",
              mode == Mode::RW ? "rw" : "rmw", iters);
  std::printf("%-8s%-35s%-10s%s\n", "Test", "Description", "Result",
              "Torn / Samples (example masks)");
  std::printf("%s\n", std::string(96, '-').c_str());

  int exit_code = 0;
  for (const auto &spec : kTests) {
    std::printf("%-8s%-35s", spec.name, spec.desc);
    if (!cpu_supports(spec.isa)) {
      std::printf("%-10s(requires %s)\n", "SKIP", isa_name(spec.isa));
      continue;
    }
    const SweepResult res = run_pairs(spec, pairs, iters, mode);
    const bool torn = res.torn_total > 0;
    if (torn) {
      exit_code = 1;
    }
    std::printf("%-10s%zu / %zu", torn ? "TORN" : "ATOMIC", res.torn_total,
                res.sample_total);
    if (torn) {
      if (pairs.size() > 1) {
        std::printf(" [%zu/%zu pairs, worst (%d,%d): %.1f%%]", res.pairs_torn,
                    pairs.size(), res.worst_pair.first, res.worst_pair.second,
                    res.worst_rate * 100.0);
      }
      const int hex_width = static_cast<int>(spec.width_bytes / 4);
      std::printf(" (");
      int shown = 0;
      for (const auto &[mask, count] : res.counts) {
        if (mask == 0 || mask == spec.full_mask) {
          continue;
        }
        std::printf("%s0x%0*" PRIx64, shown > 0 ? ", " : "", hex_width, mask);
        if (++shown == 4) {
          break;
        }
      }
      std::printf(")");
    }
    std::printf("\n");
  }
  return exit_code;
}
