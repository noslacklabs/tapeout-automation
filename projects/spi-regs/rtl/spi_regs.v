// SPI peripheral with a register file, 8 general outputs, 8 general inputs and one PWM output.
// SPI mode 0, most significant bit first. sclk, cs_n and mosi are sampled with clk, so sclk must be at most clk/8.
//   Byte 1: bit 7 = 1 to write, 0 to read; bits 3..0 = register address (bits 6..4 are ignored).
//   Next bytes: data; the address goes up by one after each byte and wraps from 15 to 0.
//   0 general outputs, 1 PWM duty (0 to 255 of 256 clocks), 2 to 7 plain storage: read and write, 0 after reset.
//   8 general inputs, 9 identification (0x5a): read only. 10 to 15 read as 0. Writes to 8 and up do nothing.
// A write takes effect only when its 8th bit has arrived; raising cs_n earlier drops the partial byte.
// miso_oe is 1 while the peripheral is selected, for a three-state pad outside this macro.
`default_nettype none
module spi_regs (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       sclk,
    input  wire       cs_n,
    input  wire       mosi,
    output reg        miso,
    output reg        miso_oe,
    input  wire [7:0] gpi,
    output wire [7:0] gpo,
    output reg        pwm
);
    reg [2:0] sclk_s;                         // two stages to synchronise, one to see the edge
    reg [1:0] cs_s, mosi_s;
    reg [7:0] gpi_a, gpi_b;
    reg [7:0] regs [0:7];
    reg [6:0] in_shift;
    reg [7:0] out_shift;
    reg [2:0] bits;
    reg       have_address, writing;
    reg [3:0] address;
    reg [7:0] pwm_count;
    integer i;

    wire selected = !cs_s[1];
    wire rise = selected &&  sclk_s[1] && !sclk_s[2];
    wire fall = selected && !sclk_s[1] &&  sclk_s[2];
    wire [7:0] byte_in   = {in_shift, mosi_s[1]};
    wire       byte_done = rise && (bits == 3'd7);
    wire [3:0] next_address = have_address ? address + 4'd1 : byte_in[3:0];   // register the next byte moves
    reg  [7:0] read_data;
    always @* begin
        if (!next_address[3])           read_data = regs[next_address[2:0]];
        else if (next_address == 4'd8)  read_data = gpi_b;
        else if (next_address == 4'd9)  read_data = 8'h5a;
        else                            read_data = 8'h00;
    end
    assign gpo = regs[0];

    always @(posedge clk) begin
        gpi_a <= gpi;
        gpi_b <= gpi_a;
        if (!rst_n) begin
            sclk_s <= 3'b000; cs_s <= 2'b11; mosi_s <= 2'b00;
            for (i = 0; i < 8; i = i + 1) regs[i] <= 8'h00;
            in_shift <= 7'd0; out_shift <= 8'h00; bits <= 3'd0;
            have_address <= 1'b0; writing <= 1'b0; address <= 4'd0;
            miso <= 1'b0; miso_oe <= 1'b0; pwm_count <= 8'd0; pwm <= 1'b0;
        end else begin
            sclk_s <= {sclk_s[1:0], sclk};
            cs_s   <= {cs_s[0], cs_n};
            mosi_s <= {mosi_s[0], mosi};
            pwm_count <= pwm_count + 8'd1;
            pwm       <= (pwm_count < regs[1]);
            miso_oe   <= selected;
            if (!selected) begin
                bits <= 3'd0; have_address <= 1'b0; writing <= 1'b0; out_shift <= 8'h00; miso <= 1'b0;
            end
            if (rise) begin
                in_shift <= byte_in[6:0];
                bits     <= bits + 3'd1;
            end
            if (fall) begin
                miso      <= out_shift[7];
                out_shift <= {out_shift[6:0], 1'b0};
            end
            if (byte_done) begin
                have_address <= 1'b1;
                address      <= next_address;
                if (!have_address) writing <= byte_in[7];
                else if (writing && !address[3]) regs[address[2:0]] <= byte_in;
                out_shift <= read_data;
            end
        end
    end
endmodule
`default_nettype wire
