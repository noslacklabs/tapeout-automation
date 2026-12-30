// S8 smoke test for ChipAuto: a serial RAM model and a short program.
// Runs on the RTL and on the routed netlist. Prints one "PASS:" or "FAIL:" per case.
//
// RAM model, from s8.v: the CPU drives MOSI from flip-flops after each rising clk and
// samples MISO on the next rising clk; SCK is high while clk is low outside IDLE. The
// model samples MOSI and drives MISO on each SCK rising edge: 8 command bits (first bit
// first), 8 high-address bits, 8 low-address bits and 8 data bits, address and data
// lowest bit first, as the CPU's serial rings send and use them.
//
// Program: 0 LDI 5 | 2 OUT | 4 ADI 1 | 6 OUT | 8 JMP 12 | 10 LDI 7 | 12 XRI 3 | 14 OUT | 16 HLT
// Expected GPO: 5, then 6, then 5 (6 ^ 3, which shows JMP skipped LDI 7), then CS stays high.
`timescale 1ns/1ps
module s8_tb;
  reg clk = 1'b0, rst = 1'b1, miso = 1'b0;
  reg [2:0] gpi = 3'b000;
  wire sck, cs_n, mosi;
  wire [2:0] gpo;
  s8 dut (.clk(clk), .rst(rst), .miso(miso), .gpi(gpi), .sck(sck), .cs_n(cs_n), .mosi(mosi), .gpo(gpo));
  always #50 clk = ~clk;   // 10 MHz, the project's clock

  reg [7:0] mem [0:255];
  integer i;
  initial begin
    for (i = 0; i < 256; i = i + 1) mem[i] = 8'hD8;   // HLT everywhere else
    mem[0] = 8'h40; mem[1] = 8'd5;    // LDI 5
    mem[2] = 8'hC8; mem[3] = 8'd0;    // OUT
    mem[4] = 8'h48; mem[5] = 8'd1;    // ADI 1
    mem[6] = 8'hC8; mem[7] = 8'd0;    // OUT
    mem[8] = 8'h80; mem[9] = 8'd12;   // JMP 12
    mem[10] = 8'h40; mem[11] = 8'd7;  // LDI 7 (skipped)
    mem[12] = 8'h68; mem[13] = 8'd3;  // XRI 3
    mem[14] = 8'hC8; mem[15] = 8'd0;  // OUT
    mem[16] = 8'hD8; mem[17] = 8'd0;  // HLT
  end

  integer edge_n = 0;
  reg [7:0] cmd, addr;
  always @(negedge cs_n) begin edge_n = 0; cmd = 0; addr = 0; end
  always @(posedge sck) if (!cs_n) begin
    if (edge_n < 8) cmd = {cmd[6:0], mosi};
    else if (edge_n >= 16 && edge_n < 24) addr = {mosi, addr[7:1]};
    if (edge_n >= 24 && edge_n < 32 && cmd == 8'h03) miso <= mem[addr][edge_n - 24];
    edge_n = edge_n + 1;
  end

  reg [2:0] seen [0:7];
  integer outs = 0;
  reg [2:0] last = 3'd0;
  // Sampled half a clock after the edge: in the routed netlist the three bits don't change at the same instant.
  always @(negedge clk) if (!rst && gpo !== last && outs < 8) begin seen[outs] = gpo; last = gpo; outs = outs + 1; end

  task check(input ok, input [8*40-1:0] name); begin
    if (ok) $display("PASS: %0s", name); else $display("FAIL: %0s", name);
  end endtask

  integer cs_falls_after_halt = 0;
  initial begin
    repeat (20) @(posedge clk);
    @(negedge clk) rst = 1'b0;
    repeat (1400) @(posedge clk);
    check(outs >= 1 && seen[0] == 3'd5, "LDI 5 then OUT shows 5");
    check(outs >= 2 && seen[1] == 3'd6, "ADI 1 then OUT shows 6");
    check(outs == 3 && seen[2] == 3'd5, "JMP skips LDI 7, XRI 3 shows 5");
    fork
      begin @(negedge cs_n) cs_falls_after_halt = 1; end
      begin repeat (400) @(posedge clk); end
    join_any
    check(cs_falls_after_halt == 0 && cs_n == 1'b1, "HLT stops RAM access");
    $finish;
  end
endmodule
