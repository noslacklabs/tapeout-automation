// UART receiver: 8 data bits, no parity, 1 stop bit. rxd may change at any time; it is synchronised here.
// Samples the middle of each bit. A start bit that is gone by its middle is ignored as noise. A byte whose
// stop bit is 0 is dropped and reported on frame_error, and reception restarts only after the line is 1 again.
`default_nettype none
module uart_rx (
    input  wire        clk,
    input  wire        rst_n,
    input  wire [11:0] clks_per_bit,
    input  wire        rxd,
    output reg  [7:0]  data,
    output reg         valid,                 // one clock per good byte
    output reg         frame_error            // one clock per dropped byte
);
    localparam IDLE = 2'd0, START = 2'd1, BITS = 2'd2, WAIT_HIGH = 2'd3;
    reg [1:0]  state, sync;
    reg [11:0] timer;
    reg [3:0]  count;
    wire line = sync[1];
    always @(posedge clk) begin
        if (!rst_n) begin
            sync <= 2'b11; state <= IDLE; timer <= 12'd0; count <= 4'd0;
            data <= 8'd0; valid <= 1'b0; frame_error <= 1'b0;
        end else begin
            sync <= {sync[0], rxd};
            valid <= 1'b0;
            frame_error <= 1'b0;
            case (state)
                IDLE: if (!line) begin
                    timer <= {1'b0, clks_per_bit[11:1]} - 12'd1;
                    state <= START;
                end
                START: if (timer != 12'd0) timer <= timer - 12'd1;
                       else begin
                    timer <= clks_per_bit - 12'd1;
                    count <= 4'd0;
                    state <= line ? IDLE : BITS;
                end
                BITS: if (timer != 12'd0) timer <= timer - 12'd1;
                      else begin
                    timer <= clks_per_bit - 12'd1;
                    count <= count + 4'd1;
                    if (count != 4'd8) data <= {line, data[7:1]};
                    else if (line) begin valid <= 1'b1; state <= IDLE; end
                    else begin frame_error <= 1'b1; state <= WAIT_HIGH; end
                end
                default: if (line) state <= IDLE;
            endcase
        end
    end
endmodule
`default_nettype wire
