#pragma once

#include <cstdint>

// Host-authoritative state replication (experimental, branch feature).
// Configure() runs from NetplaySession::Start; OnRetrace() runs at each deterministic VI retrace.
// Configure() enables it when the session config or NSMBW_HASR_LIVE asks for host-authoritative mode.
namespace HasrLive {

void Configure(bool enabled, bool isHost, uint8_t playerCount, uint32_t hostIp, uint16_t hostPort,
               uint16_t localUdpPort);
void OnRetrace(uint32_t retrace);

} // namespace HasrLive
