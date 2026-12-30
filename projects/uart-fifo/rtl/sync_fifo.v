// Synchronous FIFO, 2**ADDR entries. dout shows the oldest entry while empty is 0.
// push while full and pop while empty are ignored.
`default_nettype none
module sync_fifo #(parameter WIDTH = 8, parameter ADDR = 3) (
    input  wire             clk,
    input  wire             rst_n,
    input  wire             push,
    input  wire [WIDTH-1:0] din,
    input  wire             pop,
    output wire [WIDTH-1:0] dout,
    output wire             empty,
    output wire             full
);
    reg [WIDTH-1:0] mem [0:(1<<ADDR)-1];
    reg [ADDR:0] wptr, rptr;                 // one extra bit tells full from empty
    assign empty = (wptr == rptr);
    assign full  = (wptr[ADDR] != rptr[ADDR]) && (wptr[ADDR-1:0] == rptr[ADDR-1:0]);
    assign dout  = mem[rptr[ADDR-1:0]];
    always @(posedge clk) begin
        if (push && !full) mem[wptr[ADDR-1:0]] <= din;
        if (!rst_n) begin
            wptr <= {(ADDR+1){1'b0}};
            rptr <= {(ADDR+1){1'b0}};
        end else begin
            if (push && !full)  wptr <= wptr + 1'b1;
            if (pop  && !empty) rptr <= rptr + 1'b1;
        end
    end
endmodule
`default_nettype wire
