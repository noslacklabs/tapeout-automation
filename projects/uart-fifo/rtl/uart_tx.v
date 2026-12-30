// UART transmitter: 8 data bits, no parity, 1 stop bit, least significant bit first.
// Takes a byte when valid and ready are both 1. Each bit lasts clks_per_bit clocks.
`default_nettype none
module uart_tx (
    input  wire        clk,
    input  wire        rst_n,
    input  wire [11:0] clks_per_bit,
    input  wire [7:0]  data,
    input  wire        valid,
    output wire        ready,
    output reg         txd
);
    reg [11:0] timer;
    reg [3:0]  left;                          // bits still to send, 0 when idle
    reg [8:0]  shift;                         // stop bit and the data bits not sent yet
    wire bit_end = (timer == 12'd0);
    assign ready = (left == 4'd0);
    always @(posedge clk) begin
        if (!rst_n) begin
            txd <= 1'b1; left <= 4'd0; timer <= 12'd0; shift <= 9'h1ff;
        end else if (ready) begin
            txd <= 1'b1;
            if (valid) begin
                txd   <= 1'b0;                // start bit
                shift <= {1'b1, data};
                left  <= 4'd10;
                timer <= clks_per_bit - 12'd1;
            end
        end else if (!bit_end) begin
            timer <= timer - 12'd1;
        end else begin
            left  <= left - 4'd1;
            timer <= clks_per_bit - 12'd1;
            if (left != 4'd1) begin
                txd   <= shift[0];
                shift <= {1'b1, shift[8:1]};
            end
        end
    end
endmodule
`default_nettype wire
